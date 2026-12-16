"""Risk agent: acts on the intelligence layer's live view of open trades (alerts, % of max loss, marks) and on
portfolio-level loss and concentration, which the intelligence layer does not aggregate."""
from collections import defaultdict
from decimal import Decimal

from apps.agents import conf
from apps.agents.base import BaseAgent, Situation


def _f(value):
    return None if value is None else float(value)


class RiskAgent(BaseAgent):
    name = "risk"
    title = "Risk agent"
    role = """You protect capital on the paper portfolios.
- For a live alert on an open trade: read the trade (get_open_trades) and its history; decide between doing nothing,
  acknowledging the alert, pausing the strategy (no new trades) or flattening it (close its positions).
- Flatten only when the loss is large or still growing and the strategy's own exit is unlikely to fire in time.
- For a portfolio daily loss above the limit: pause the strategies that are losing; tell the coordinator.
- For a concentrated position: do not trade it yourself; tell the rebalance agent with the numbers.
After you flatten anything, tell the rebalance agent so it can check the portfolio."""

    def detect(self, ctx):
        from apps.intelligence.models import EpisodeLiveSnapshot, LiveAlert, TradeEpisode

        out = []
        hard_loss_pct = conf.threshold(self.name, "flatten_at_pct_of_max_loss", 90.0)
        alert_severities = conf.thresholds(self.name).get("alert_severities") or ["HIGH"]
        open_ids = list(TradeEpisode.objects.filter(status="OPEN").values_list("pk", flat=True)[:200])
        latest = {}
        for snap in EpisodeLiveSnapshot.objects.filter(episode_id__in=open_ids).select_related("episode").order_by(
                "episode_id", "-observed_at"):
            latest.setdefault(snap.episode_id, snap)
        for snap in latest.values():
            episode = snap.episode
            if snap.pct_of_max_loss is not None and float(snap.pct_of_max_loss) >= hard_loss_pct and episode.instance_id:
                out.append(Situation(
                    key=f"maxloss:{episode.pk}", kind="max_loss_breach", severity="CRITICAL",
                    title=f"{episode.instrument_symbol} trade at {float(snap.pct_of_max_loss):.0f}% of max loss",
                    facts={"episode_id": episode.pk, "strategy_instance_id": episode.instance_id, "symbol": episode.instrument_symbol,
                           "pct_of_max_loss": _f(snap.pct_of_max_loss), "limit_pct": hard_loss_pct,
                           "mark_pnl": _f(snap.mark_pnl), "currency": episode.currency},
                    portfolio_id=episode.portfolio_id, strategy_instance_id=episode.instance_id,
                    # Fixed playbook: too urgent to wait for the model.
                    playbook=[("flatten_strategy", {"strategy_instance_id": episode.instance_id},
                               f"open trade at {float(snap.pct_of_max_loss):.1f}% of max loss, limit {hard_loss_pct}%")]))
        alerts = (LiveAlert.objects.select_related("episode").filter(
            acknowledged_at__isnull=True, severity__in=alert_severities, episode__status="OPEN").order_by("-last_seen")[:15])
        for alert in alerts:
            snap = latest.get(alert.episode_id)
            out.append(Situation(
                key=f"alert:{alert.pk}", kind="live_alert", severity="HIGH" if alert.severity == "HIGH" else "MEDIUM",
                title=f"{alert.rule_id} on {alert.episode.instrument_symbol}",
                facts={"alert": {"alert_id": alert.pk, "rule": alert.rule_id, "severity": alert.severity, "text": alert.text,
                                 "occurrences": alert.occurrences, "details": alert.details},
                       "trade": {"episode_id": alert.episode_id, "strategy_instance_id": alert.episode.instance_id,
                                 "strategy": alert.episode.instance_name, "symbol": alert.episode.instrument_symbol,
                                 "direction": alert.episode.direction, "currency": alert.episode.currency,
                                 "mark_pnl": _f(snap.mark_pnl) if snap else None,
                                 "pct_of_max_loss": _f(snap.pct_of_max_loss) if snap else None}},
                portfolio_id=alert.episode.portfolio_id, strategy_instance_id=alert.episode.instance_id))
        out.extend(self._daily_loss(ctx, latest))
        out.extend(self._concentration(ctx))
        return out

    def _daily_loss(self, ctx, latest):
        """Per portfolio and currency (never mixed): closed today + open marks, against the account's NAV."""
        from apps.intelligence.models import TradeEpisode
        from apps.portfolios.models import TradingPortfolio

        limit_pct = conf.threshold(self.name, "daily_loss_pct", 3.0)
        day = ctx.now.replace(hour=0, minute=0, second=0, microsecond=0)
        totals = defaultdict(Decimal)
        for episode in TradeEpisode.objects.filter(closed_at__gte=day).exclude(status="OPEN").only(
                "portfolio_id", "currency", "net_pnl"):
            totals[(episode.portfolio_id, episode.currency)] += episode.net_pnl or 0
        for snap in latest.values():
            totals[(snap.episode.portfolio_id, snap.episode.currency)] += (snap.mark_pnl or 0)
        out = []
        for (portfolio_id, currency), pnl in totals.items():
            portfolio = TradingPortfolio.objects.select_related("account").filter(pk=portfolio_id).first()
            nav = portfolio.account.net_liquidation if portfolio and portfolio.account_id else None
            if not nav or pnl >= 0 or (portfolio.account.base_currency or currency) != currency:
                continue
            loss_pct = float(-pnl / nav * 100)
            if loss_pct >= limit_pct:
                out.append(Situation(
                    key=f"dailyloss:{portfolio_id}:{currency}:{ctx.now.date()}", kind="daily_loss", severity="HIGH",
                    title=f"Portfolio #{portfolio_id} down {loss_pct:.2f}% today",
                    facts={"portfolio_id": portfolio_id, "currency": currency, "pnl_today": round(float(pnl), 2),
                           "nav": float(nav), "loss_pct": round(loss_pct, 1), "limit_pct": limit_pct},
                    portfolio_id=portfolio_id))
        return out

    def _concentration(self, ctx):
        from apps.portfolios.models import PortfolioPosition

        limit = conf.threshold(self.name, "max_position_weight_pct", 25.0)
        by_portfolio = defaultdict(list)
        for p in PortfolioPosition.objects.select_related("instrument__market_state", "portfolio__account").exclude(quantity=0):
            state = getattr(p.instrument, "market_state", None)
            price = state.reference_price if state and state.reference_price else p.market_price
            value = abs(p.quantity * (price or 0) * Decimal(p.instrument.multiplier or 1))
            by_portfolio[p.portfolio_id].append((p, value))
        out = []
        for portfolio_id, rows in by_portfolio.items():
            nav = rows[0][0].portfolio.account.net_liquidation if rows[0][0].portfolio.account_id else None
            if not nav:
                continue
            for position, value in rows:
                weight = float(value / nav * 100)
                if weight >= limit:
                    out.append(Situation(
                        key=f"concentration:{portfolio_id}:{position.instrument_id}", kind="concentration", severity="MEDIUM",
                        title=f"{position.instrument.symbol} is {weight:.0f}% of portfolio #{portfolio_id}",
                        facts={"portfolio_id": portfolio_id, "symbol": position.instrument.symbol,
                               "weight_pct": round(weight), "limit_pct": limit},
                        portfolio_id=portfolio_id))
        return out
