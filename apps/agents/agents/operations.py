"""Operations agent: keeps the platform running and makes silent failures loud.

What it handles (phase 1):
- Zerodha login (password + TOTP) stays with a person. On a trading day, a session that needs a login and has enabled
  strategies or open positions is reported at `login_reminder_at` (08:30) and escalated as CRITICAL at
  `login_page_at` (09:05).
- A Zerodha session that lost its broker child's token while the platform still holds a valid one (K1): re-send the
  stored token (push_kite_token, LOW risk). Playbook, no model.
- Market data stalled (operator alert): broadcast "freeze new entries" to every agent once, and "resume" when the
  feed is back.
- Every other operator alert (held strategy not managed, board engine disconnected, holiday list out of date, enable
  refused) and orders stuck in BROKER_BLOCKED (O10) or material reconciliation breaks: reported to the Coordinator
  and listed under "Needs a person" until they clear.
- An operator alert code it does not know: the model triages it (read the alert, decide who should act).

It runs every 60 s in the session and pre-open, every 5 min otherwise.
"""
from datetime import timedelta

from apps.agents import bus, clock, conf
from apps.agents.base import BaseAgent, Situation

KNOWN_ALERTS = {"BROKER_LOGIN_REQUIRED", "MARKET_DATA_STALLED", "HELD_STRATEGY_NOT_MANAGED",
                "BOARD_ENGINE_DISCONNECTED_WITH_POSITIONS", "BROKER_HOLIDAYS_OUT_OF_DATE", "STRATEGY_ENABLE_REFUSED"}
TOKEN_LOST_STATUSES = {"DISCONNECTED", "WAITING_FOR_LOGIN"}
FROZEN_FLAG = "entries_frozen_since"


def _report(topic, text, body=None, *, priority="NORMAL", correlation_id=""):
    def handle(run):
        bus.send("operations", "coordinator", topic, text=text, body=body or {}, priority=priority,
                 correlation_id=correlation_id)
        return {"reported_to": "coordinator", "topic": topic}
    return handle


def _broadcast_freeze(alert):
    def handle(run):
        from apps.agents.runtime import remember

        bus.send("operations", "*", "data_stalled", priority="HIGH",
                 text=f"Market data stalled: {alert['detail']} Freeze new entries until the feed is back."[:500],
                 body={"alert": alert}, correlation_id="market_data")
        remember("operations", FROZEN_FLAG, alert.get("since") or "now")
        return {"broadcast": "data_stalled"}
    return handle


def _broadcast_resume(since):
    def handle(run):
        from apps.agents.runtime import remember

        bus.send("operations", "*", "data_resumed", text="Market data is flowing again. Entries may resume.",
                 body={"stalled_since": since}, correlation_id="market_data")
        remember("operations", FROZEN_FLAG, None)
        return {"broadcast": "data_resumed"}
    return handle


class OperationsAgent(BaseAgent):
    name = "operations"
    title = "Operations agent"
    role = """You keep the platform running: broker sessions, market data, stuck orders, reconciliation. Known problems
are handled by code before you are asked. You are asked about an alert code nobody has seen before: read it (and
get_system_status if useful), decide who should act, and tell the coordinator in one short message. You cannot log in
to Zerodha; only a person can."""

    def detect(self, ctx):
        from apps.core.operator_alerts import compute_alerts

        alerts = compute_alerts(ctx.now)
        out = self._login(ctx) + self._token_lost(ctx) + self._alerts(ctx, alerts) + self._data_resumed(ctx, alerts)
        return out + self._broker_blocked(ctx) + self._recon_breaks(ctx)

    # ---- broker sessions ---------------------------------------------------------------------------------------
    def _sessions_needing_login(self):
        from apps.broker_gateway.models import BrokerGatewaySession
        from apps.portfolios.models import PortfolioPosition
        from apps.strategies.models import StrategyInstance

        out = []
        for session in BrokerGatewaySession.objects.filter(broker="ZERODHA", deleted_at__isnull=True):
            if session.has_valid_kite_token():
                continue
            strategies = StrategyInstance.objects.filter(portfolio__gateway_session=session, enabled=True).count()
            positions = PortfolioPosition.objects.filter(portfolio__gateway_session=session).exclude(quantity=0).count()
            if strategies or positions:
                out.append((session, strategies, positions))
        return out

    def _login(self, ctx):
        reminder = conf.threshold(self.name, "login_reminder_at")
        page = conf.threshold(self.name, "login_page_at")
        if not clock.passed_today(reminder, ctx.now):
            return []
        stage = "page" if clock.passed_today(page, ctx.now) else "reminder"
        today = clock.today(ctx.now)
        out = []
        for session, strategies, positions in self._sessions_needing_login():
            text = (f"Zerodha login needed for '{session.display_name}': {strategies} enabled strategies and "
                    f"{positions} open positions are not managed until someone logs in (Broker Sessions page).")
            out.append(Situation(
                key=f"login:{session.pk}:{today}", kind="zerodha_login_needed",
                severity="CRITICAL" if stage == "page" else "HIGH", title=f"Zerodha login needed ({stage})",
                facts={"session": str(session.pk), "stage": stage, "strategies": strategies, "positions": positions},
                needs_person=True, target_key=f"session:{session.pk}",
                handler=_report("login_required", text, {"session_id": str(session.pk), "stage": stage},
                                priority="HIGH" if stage == "page" else "NORMAL", correlation_id=f"session:{session.pk}")))
        return out

    def _token_lost(self, ctx):
        from apps.broker_gateway.models import BrokerGatewaySession

        out = []
        rows = BrokerGatewaySession.objects.filter(broker="ZERODHA", deleted_at__isnull=True,
                                                   status__in=TOKEN_LOST_STATUSES)
        for session in rows:
            if not session.has_valid_kite_token():
                continue
            # Facts change every few minutes while the problem lasts, so a failed push is tried again after its cooldown.
            bucket = int(ctx.now.timestamp() // (60 * conf.threshold(self.name, "token_push_cooldown_minutes")))
            out.append(Situation(
                key=f"token:{session.pk}", kind="kite_token_lost", severity="HIGH",
                title=f"'{session.display_name}' is {session.status} although the platform holds a valid Kite token",
                facts={"session": str(session.pk), "status": session.status, "bucket": bucket},
                target_key=f"session:{session.pk}",
                playbook=[("push_kite_token", {"session_id": str(session.pk)},
                           f"session {session.status} with a valid stored token (K1): re-send it to the broker child")]))
        return out

    # ---- operator alerts ---------------------------------------------------------------------------------------
    def _alerts(self, ctx, alerts):
        out = []
        today = clock.today(ctx.now)
        # One situation per alert code: several broker sessions can raise the same alert, and their "since" (often a
        # row's updated_at, which moves with every heartbeat) must not count as a new fact, or the same alert is
        # reported to the coordinator on every run.
        by_code = {}
        for alert in alerts:
            by_code.setdefault(alert.get("code", ""), []).append(alert)
        for code, same in by_code.items():
            alert = same[0]
            if code == "BROKER_LOGIN_REQUIRED":
                continue  # handled by _login with its own timing
            facts = {"code": code, "severity": alert.get("severity"),
                     "detail": sorted({str(a.get("detail") or "") for a in same}), "count": len(same)}
            severity = "CRITICAL" if alert.get("severity") == "CRITICAL" else "MEDIUM"
            if code == "MARKET_DATA_STALLED":
                out.append(Situation(key=f"alert:{code}:{today}", kind="market_data_stalled", severity="CRITICAL",
                                     title=alert.get("title", code), facts={"code": code, "since": alert.get("since")},
                                     target_key="market_data", handler=_broadcast_freeze(alert)))
            elif code in KNOWN_ALERTS:
                out.append(Situation(
                    key=f"alert:{code}", kind=f"alert:{code}"[:48], severity=severity, title=alert.get("title", code),
                    facts=facts, needs_person=True, target_key=f"alert:{code}",
                    handler=_report("needs_person", f"{alert.get('title', code)}: {alert.get('detail', '')}"[:500],
                                    {"alert": alert}, priority="HIGH" if severity == "CRITICAL" else "NORMAL",
                                    correlation_id=f"alert:{code}")))
            else:
                out.append(Situation(key=f"alert:{code}", kind="alert_unknown", severity=severity,
                                     title=alert.get("title", code), facts=facts, target_key=f"alert:{code}"))
        return out

    def _data_resumed(self, ctx, alerts):
        from apps.agents.runtime import recall

        since = recall(self.name, FROZEN_FLAG)
        if not since or any(a.get("code") == "MARKET_DATA_STALLED" for a in alerts):
            return []
        return [Situation(key=f"data_resumed:{since}", kind="market_data_resumed", severity="MEDIUM",
                          title="Market data is flowing again", facts={"stalled_since": since},
                          target_key="market_data", handler=_broadcast_resume(since))]

    # ---- orders and reconciliation -----------------------------------------------------------------------------
    def _broker_blocked(self, ctx):
        from apps.oms.models import Order

        minutes = conf.threshold(self.name, "broker_blocked_minutes")
        rows = (Order.objects.select_related("intent__instrument")
                .filter(status="BROKER_BLOCKED", updated_at__lte=ctx.now - timedelta(minutes=minutes))
                .order_by("updated_at")[:20])
        out = []
        for order in rows:
            intent = order.intent
            out.append(Situation(
                key=f"blocked:{order.internal_id}", kind="order_broker_blocked", severity="HIGH",
                title=f"{intent.side} {intent.instrument.symbol} stuck in BROKER_BLOCKED for over {minutes} min",
                facts={"order_id": order.internal_id, "symbol": intent.instrument.symbol, "origin": intent.origin,
                       "strategy_instance_id": intent.strategy_instance_id},
                portfolio_id=intent.portfolio_id, strategy_instance_id=intent.strategy_instance_id,
                needs_person=True, target_key=f"order:{order.internal_id}",
                handler=_report("needs_person", f"Order {order.internal_id} ({intent.side} {intent.instrument.symbol}) "
                                f"has been BROKER_BLOCKED for over {minutes} min. It cannot be cancelled from the "
                                f"platform yet (review item L4/O10) and could go out the next day.",
                                {"order_id": order.internal_id}, priority="HIGH",
                                correlation_id=f"order:{order.internal_id}")))
        return out

    def _recon_breaks(self, ctx):
        from apps.reconciliation.models import ReconciliationBreak

        minutes = conf.threshold(self.name, "recon_break_minutes")
        rows = list(ReconciliationBreak.objects.filter(resolved=False, material=True,
                                                       created_at__lte=ctx.now - timedelta(minutes=minutes))
                    .order_by("created_at").values("id", "category", "severity")[:20])
        if not rows:
            return []
        ids = sorted(r["id"] for r in rows)
        return [Situation(
            key="recon_breaks", kind="recon_breaks_material", severity="HIGH",
            title=f"{len(rows)} material reconciliation break(s) open for over {minutes} min",
            facts={"break_ids": ids, "categories": sorted({r["category"] for r in rows})},
            needs_person=True, target_key="reconciliation",
            handler=_report("needs_person", f"{len(rows)} material reconciliation break(s) are open for over {minutes} "
                            f"min (categories: {', '.join(sorted({r['category'] for r in rows}))}). The platform's "
                            f"positions or orders differ from the broker's.", {"break_ids": ids}, priority="HIGH",
                            correlation_id="reconciliation"))]
