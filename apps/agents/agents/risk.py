"""Risk agent: acts on open positions that are going wrong. Pre-trade risk checks one order at a time and the live
monitor only raises alerts; this agent decides what to do about them.

What it handles (phase 3):
- An open trade that has lost `flatten_at_loss_pct` (90%) of its max loss, with a fresh quote: flatten the strategy by
  playbook, no model. flatten_strategy is HIGH risk, so a person approves it unless AGENTS_AUTO_HIGH_RISK lets the
  Risk agent run it alone in AUTO.
- A portfolio whose loss today passes `daily_loss_pct` of its account's net liquidation: pause the strategies that
  lost today (MEDIUM) and propose the portfolio kill switch (HIGH). No model.
- An unacknowledged HIGH live alert (strike close, profit given back, hedge leg unfilled, a manual order on the
  trade's contracts): the model decides between waiting, pausing and flattening, then acknowledges the alert.
- An option entry still being built (fewer legs filled than the structure needs, inside its wait of two bars of the
  strategy's timeframe, `entry_window.py`) is left alone: no flatten playbook and no alert review until the wait is
  over. Pausing is refused for a strategy holding an open option trade (a paused strategy's exits stop too).
- A high-impact event within `event_hours_ahead` while option trades are open: the model decides whether to pause new
  entries or wait.

It runs every 30 s in the session while trades are open or alerts wait, and when the live monitor wakes it.
"""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal


from apps.agents import clock, conf
from apps.agents.base import BaseAgent, Situation
from apps.agents.entry import entry_wait, holds_open_option_trade

# Alerts measured on the structure itself: meaningless while an option entry is still being built.
ENTRY_SENSITIVE_RULES = {"ADVERSE_EXCURSION", "SHORT_STRIKE_PROXIMITY", "SOFT_EXIT_PROXIMITY", "HEDGE_LEG_UNFILLED"}


def _open_episodes():
    from apps.intelligence.models import TradeEpisode

    return list(TradeEpisode.objects.filter(status="OPEN").order_by("opened_at")[:200])


class RiskAgent(BaseAgent):
    name = "risk"
    title = "Risk agent"
    role = """You protect capital on open positions. Code already flattens trades at 90% of their max loss and stops a
portfolio whose daily loss passed its limit; you are asked about the cases that need judgment:
- A HIGH live alert on an open trade. Read the trade (get_open_trades), its history and lessons (your memory block).
  Choose ONE: wait (the strategy's own exits may handle it), pause_strategy, or flatten_strategy (close the position
  now; a person approves it). Pausing stops the strategy completely, its exits and stops included, and leaves the
  position unmanaged; it is refused while the strategy holds an open option trade. For an open option trade choose
  wait or flatten_strategy. Too-eager flattening locks in losses that would have recovered: flatten only when the
  facts show the risk is real and growing. Then acknowledge_alert with your reason, whatever you chose.
- An option entry still missing a leg after its wait (the alert's "entry" facts): if the leg's order is still working,
  the strategy may still complete it, so wait; the strategy itself closes the half-built structure once the leg's
  order is final. Propose flatten_strategy only when the strategy cannot do that (for example it is paused).
- A high-impact event ahead while option trades are open: decide whether to pause new entries on the affected
  strategies or wait. Never flatten only because an event is coming.
You never place orders yourself and never compute quantities."""

    def has_work(self, now, phase):
        from apps.intelligence.models import LiveAlert, TradeEpisode

        return TradeEpisode.objects.filter(status="OPEN").exists() or LiveAlert.objects.filter(
            acknowledged_at__isnull=True, severity="HIGH", episode__status="OPEN").exists()

    def detect(self, ctx):
        episodes = _open_episodes()
        if not episodes:
            return []
        building = {e.instance_id for e in episodes if e.asset_family == "OPTION" and entry_wait(e.instance_id, ctx.now)}
        flattening = self._max_loss([e for e in episodes if e.instance_id not in building])
        covered = {s.strategy_instance_id for s in flattening}
        return (flattening + self._daily_loss(ctx, episodes) + self._alerts(covered, building, ctx.now)
                + self._events(ctx, episodes))

    # ---- max loss ------------------------------------------------------------------------------------------------
    def _max_loss(self, episodes):
        from apps.agents.tools.read_more import open_trade_row

        limit = conf.threshold(self.name, "flatten_at_loss_pct")
        out = []
        for episode in episodes:
            row = open_trade_row(episode)
            loss = row["loss_pct_of_max_loss"]
            if loss is None or loss < limit or row["quote"] != "FRESH":
                continue
            bucket = int(loss // 5) * 5  # a new proposal only when the loss grows by another 5 points
            out.append(Situation(
                key=f"maxloss:{episode.pk}", kind="max_loss_reached", severity="CRITICAL",
                title=f"{episode.instance_name}: open loss is {loss:.0f}% of the trade's max loss",
                facts={"episode_id": episode.pk, "loss_bucket_pct": bucket, "limit_pct": limit},
                portfolio_id=episode.portfolio_id, strategy_instance_id=episode.instance_id,
                target_key=f"strategy:{episode.instance_id}",
                playbook=[("flatten_strategy", {"strategy_instance_id": episode.instance_id},
                           f"open loss {loss:.0f}% of max loss (limit {limit:.0f}%), quote fresh: flatten by playbook")]))
        return out

    # ---- daily loss ----------------------------------------------------------------------------------------------
    def _daily_loss(self, ctx, episodes):
        from apps.agents.tools.read_more import latest_snapshot
        from apps.intelligence.models import TradeEpisode
        from apps.portfolios.models import TradingPortfolio
        from apps.strategies.models import StrategyInstance

        start = clock.at_today("00:00", ctx.now)
        by_portfolio = defaultdict(lambda: defaultdict(Decimal))  # portfolio -> instance -> P&L today
        for episode in TradeEpisode.objects.filter(status__in=["CLOSED", "EXPIRED"], closed_at__gte=start,
                                                   portfolio_id__isnull=False):
            by_portfolio[episode.portfolio_id][episode.instance_id] += Decimal(str(episode.net_pnl))
        for episode in episodes:
            snap = latest_snapshot(episode)
            if episode.portfolio_id and snap is not None and snap.mark_pnl is not None:
                by_portfolio[episode.portfolio_id][episode.instance_id] += Decimal(str(snap.mark_pnl))
        limit_pct = Decimal(str(conf.threshold(self.name, "daily_loss_pct")))
        out = []
        for portfolio in TradingPortfolio.objects.select_related("account").filter(pk__in=list(by_portfolio)):
            capital = Decimal(str(portfolio.account.net_liquidation or 0))
            total = sum(by_portfolio[portfolio.pk].values(), Decimal(0))
            if capital <= 0 or total >= 0 or -total < capital * limit_pct / 100:
                continue
            losing = [iid for iid, pnl in by_portfolio[portfolio.pk].items() if pnl < 0]
            enabled = list(StrategyInstance.objects.filter(pk__in=losing, enabled=True)
                           .exclude(state__in=["PAUSED", "DISABLED", "KILLED"]).values_list("pk", flat=True))
            pct = float(-total / capital * 100)
            why = f"portfolio {portfolio.name} is down {pct:.2f}% today (limit {limit_pct}%)"
            # A strategy holding an open option trade is not paused: its exits would stop with it.
            playbook = [("pause_strategy", {"strategy_instance_id": iid}, f"{why}; this strategy lost today")
                        for iid in sorted(enabled) if not holds_open_option_trade(iid)]
            playbook.append(("set_kill_switch", {"scope": "PORTFOLIO", "scope_id": str(portfolio.pk)},
                             f"{why}: stop new orders until a person reviews"))
            out.append(Situation(
                key=f"dailyloss:{portfolio.pk}:{clock.today(ctx.now)}", kind="daily_loss_limit", severity="CRITICAL",
                title=f"{portfolio.name} is down {pct:.2f}% today",
                facts={"portfolio_id": portfolio.pk, "loss_pct": round(pct, 1), "limit_pct": float(limit_pct)},
                portfolio_id=portfolio.pk, target_key=f"portfolio:{portfolio.pk}", playbook=playbook))
        return out

    # ---- live alerts ---------------------------------------------------------------------------------------------
    def _alerts(self, covered, building=(), now=None):
        from apps.agents.tools.read_more import open_trade_row
        from apps.intelligence.models import LiveAlert
        from apps.intelligence.services.entry_window import entry_progress_for

        severity = conf.threshold(self.name, "alert_severity")
        rows = (LiveAlert.objects.select_related("episode")
                .filter(acknowledged_at__isnull=True, severity=severity, episode__status="OPEN")
                .order_by("-last_seen")[:20])
        out = []
        for alert in rows:
            episode = alert.episode
            if episode.instance_id in covered:
                continue
            if episode.instance_id in building and alert.rule_id in ENTRY_SENSITIVE_RULES:
                continue  # the entry is still inside its wait; the live monitor raises it again if it is still true
            trade = open_trade_row(episode)
            facts = {"alert": {"id": alert.pk, "rule": alert.rule_id, "text": alert.text, "details": alert.details,
                               "occurrences": alert.occurrences}, "trade": trade}
            entry = entry_progress_for(episode.instance_id, now) if episode.asset_family == "OPTION" and now else None
            if entry is not None:
                facts["entry"] = entry.facts(now)
            loss = trade.get("loss_pct_of_max_loss")
            # Looked at again only when something a decision rests on changes, not on every P&L tick.
            decision = {"alert": alert.pk, "rule": alert.rule_id, "severity": alert.severity,
                        "loss_bucket_pct": None if loss is None else int(loss // 10) * 10, "quote": trade.get("quote"),
                        "legs_filled": entry.legs_filled if entry else None}
            out.append(Situation(
                key=f"alert:{alert.pk}", kind=f"live_alert:{alert.rule_id}"[:48], severity="HIGH",
                title=f"{episode.instance_name}: {alert.text}"[:200], facts=facts, decision_facts=decision,
                portfolio_id=episode.portfolio_id, strategy_instance_id=episode.instance_id,
                target_key=f"strategy:{episode.instance_id}"))
        return out

    # ---- events ahead --------------------------------------------------------------------------------------------
    def _events(self, ctx, episodes):
        from apps.intelligence.models import ContextItem

        options = [e for e in episodes if e.asset_family == "OPTION"]
        if not options:
            return []
        hours = conf.threshold(self.name, "event_hours_ahead")
        events = ContextItem.objects.filter(kind="EVENT", impact="high", region__in=["IN", "US"],
                                            event_time__gte=ctx.now, event_time__lte=ctx.now + timedelta(hours=hours))
        out = []
        for event in events.order_by("event_time")[:3]:
            out.append(Situation(
                key=f"event:{event.pk}", kind="event_ahead", severity="MEDIUM",
                title=f"High-impact event in under {hours} h: {event.title}"[:200],
                facts={"event": {"title": event.title, "type": event.event_type, "region": event.region,
                                 "at": event.event_time.isoformat()},
                       "open_option_trades": [{"strategy_instance_id": e.instance_id, "strategy": e.instance_name,
                                               "symbol": e.instrument_symbol} for e in options[:10]]},
                target_key=f"event:{event.pk}"))
        return out
