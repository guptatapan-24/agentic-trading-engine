"""Why did a strategy (not) trade on a day? One check after the other, in the order the system itself works, from stored
records only. The first check that says STOP is the answer. Where nothing was recorded, the step says so instead of guessing.
"""
from collections import Counter
from datetime import timedelta

from django.utils import timezone

from apps.intelligence.assistant.facts import STATE_WORDS, broker, day_window, fact, today

OK, STOP, UNKNOWN, SKIPPED = "OK", "STOP", "UNKNOWN", "SKIPPED"
GATES = {
    "ENTRY_WINDOW_CLOSED": "It was outside the hours in which the strategy may open a trade",
    "ENTRY_CUTOFF": "It was too late in the day to open a new trade",
    "NO_EXPIRY": "No option expiry was inside the allowed number of days",
    "MISSING_BOUNDARY": "Data needed for the entry score was missing",
    "ENTRY_GATE_CLOSED": "The entry score was below the minimum",
    "NO_LIQUID_STRUCTURE": "The options were not traded actively enough",
    "UNSUPPORTED_PROVIDER": "The option prices came from a source this strategy cannot use",
    "NO_ELIGIBLE_STRUCTURE": "No option combination passed the quality checks",
    "NO_IBKR_STRUCTURE": "The broker does not offer the contracts that were needed",
    "EXPIRY_ALREADY_ENTERED": "The strategy already traded this expiry, and it trades each expiry once",
    "REENTRY_WAIT": "The strategy closed a trade a short while ago and waits before opening another",
    "DAILY_ENTRY_CAP": "The strategy already made its most trades allowed for the day",
    "NO_ENTRY_AFTER_LOSS": "A trade closed at a loss earlier today, so the strategy stopped for the day",
    "ENTRY_COST_TOO_HIGH": "The fees and spread would have taken too much of the premium collected",
    "TQS_BELOW_MIN": "The trade quality score was below the minimum",
    "ENTRY_PERSIST": "The entry checks had not passed for enough minutes in a row yet",
}
DEAD_ORDERS = ("REJECTED", "CANCELLED", "EXPIRED", "BROKER_BLOCKED")


def _step(name, state, text, **extra):
    return {"step": name, "state": state, "text": text, **extra}


def _switches(instance):
    from apps.risk.models import KillSwitch

    from django.db.models import Q

    # The same scopes the risk checks use (apps.risk.services._matching_kill_switches). A switch on one
    # instrument is left out: it applies to the option legs, which are only known when an order is made.
    account = instance.portfolio.account
    sid = str(instance.pk)
    query = (Q(scope__iexact="GLOBAL", scope_id__in=["", "*"])
             | Q(scope__iexact="ACCOUNT", scope_id__in=[str(account.pk), account.account_id])
             | Q(scope__iexact="PORTFOLIO", scope_id=str(instance.portfolio_id))
             | Q(scope__iexact="STRATEGY", scope_id=sid) | Q(scope__iexact="STRATEGY_INSTANCE", scope_id=sid))
    scopes = {k.upper() for k in KillSwitch.objects.filter(query, enabled=True).values_list("scope", flat=True)}
    if instance.kill_switch or instance.state == "KILLED" or scopes & {"STRATEGY", "STRATEGY_INSTANCE"}:
        return _step("Switched on", STOP, "The kill switch of this strategy is on")
    if "GLOBAL" in scopes:
        return _step("Switched on", STOP, "The kill switch for the whole system is on")
    if scopes:
        return _step("Switched on", STOP, "A kill switch for the account this strategy trades in is on")
    if not instance.enabled:
        return _step("Switched on", STOP, "The strategy is switched off now")
    if instance.state in ("BLOCKED", "ERROR", "PAUSED"):
        return _step("Switched on", STOP, f"{STATE_WORDS[instance.state]}{': ' + instance.block_reason if instance.block_reason else ''}")
    if instance.state in ("WARMING_UP", "SUBSCRIBING", "ACTIVATING"):
        return _step("Switched on", STOP, f"The strategy is not ready yet: {STATE_WORDS[instance.state].lower()}")
    return _step("Switched on", OK, f"The strategy is on ({STATE_WORDS.get(instance.state, instance.state).lower()})")


def _decisions(rows):
    """(the decision step, the entry row or None) from the strategy's own ledger rows of the day, newest first."""
    evaluated = [r for r in rows if r["decision"] != "NOT_EVALUATED"]
    if not evaluated:
        why = rows[0]["reason"] if rows else "No finished price bar reached the strategy"
        return _step("Checked the market", STOP, why, checks=0), None
    entries = [r for r in evaluated if r["decision"] in ("ENTERED", "TARGET_SET")]
    if entries:
        return _step("Found a trade", OK, entries[0]["reason"], checks=len(evaluated)), entries[0]
    holding = next((r for r in evaluated if r["decision"] in ("HOLDING", "ORDERS_WORKING")), None)
    if holding:
        return _step("Found a trade", STOP, "It already held a position or had orders working, so it did not look for a new trade", checks=len(evaluated)), None
    waiting = next((r for r in evaluated if r["decision"] in ("AWAITING_QUOTES", "ERROR")), None)
    if waiting and waiting is evaluated[0]:
        return _step("Found a trade", STOP, waiting["reason"], checks=len(evaluated)), None
    refused = [r for r in evaluated if r["decision"] == "NO_TRADE"]
    if not refused:
        return _step("Found a trade", UNKNOWN, evaluated[0]["reason"] or "The reason was not recorded", checks=len(evaluated)), None
    # Opening hours stop every strategy at some point of the day; the reason that counts is the one during trading hours.
    inside = [r for r in refused if r["status"] not in ("ENTRY_WINDOW_CLOSED", "ENTRY_CUTOFF")] or refused
    code, _ = Counter(r["status"] for r in inside).most_common(1)[0]
    last = next(r for r in inside if r["status"] == code)
    times = sum(r["status"] == code for r in inside)
    step = _step("Found a trade", STOP, GATES.get(code, last["reason"] or "The rules gave no signal"), checks=len(evaluated), times=times,
                 system_reason=last["reason"], details=(last["reason_details"] or [])[:4],
                 last_checked=last["time"].isoformat() if last["time"] else None)
    scores = (("entry score", "rps", "rps_threshold", "rps_passed"), ("IV score", "iv_score", "iv_score_threshold", "iv_passed"),
              ("quality", "tqs", "tqs_threshold", "tqs_passed"))
    step["scores"] = [{"name": name, "value": str(last[value])[:8], "needed": str(last[limit])[:8], "passed": last.get(passed)}
                      for name, value, limit, passed in scores if last.get(value) is not None and last.get(limit) is not None]
    return step, None


def _orders(instance, start, end):
    from django.db.models import Q

    from apps.oms.models import OrderIntent

    intents = list(OrderIntent.objects.filter(Q(strategy_instance=instance) | Q(attributions__strategy_instance=instance), created_at__gte=start, created_at__lt=end)
                   .distinct().prefetch_related("risk_checks", "order__status_history").order_by("created_at"))
    if not intents:
        return [_step("Orders created", STOP, "The trade was chosen but no order was created. The Orders & Activity page has the details")]
    steps = [_step("Orders created", OK, f"{len(intents)} order{'s' if len(intents) > 1 else ''} created")]
    refused = [c for i in intents for c in i.risk_checks.all() if c.decision in ("REJECTED", "HELD")]
    if refused:
        return steps + [_step("Risk checks", STOP, f"The risk checks said no: {refused[0].reason}")]
    steps.append(_step("Risk checks", OK, "Passed"))
    orders = [i.order for i in intents if getattr(i, "order", None)]
    filled = [o for o in orders if o.filled_quantity]
    dead = [o for o in orders if o.status in DEAD_ORDERS]
    if filled:
        return steps + [_step("Broker", OK, f"{len(filled)} of {len(orders)} orders were filled")]
    if dead:
        reasons = [h.reason for o in dead for h in sorted(o.status_history.all(), key=lambda h: h.occurred_at, reverse=True) if h.reason]
        return steps + [_step("Broker", STOP, f"Order {dead[0].status.lower().replace('_', ' ')}{': ' + reasons[0] if reasons else ''}")]
    error = next((i.operation_error for i in intents if i.operation_error), "")
    return steps + [_step("Broker", STOP if error else UNKNOWN, error or "The orders are still waiting to be filled")]


def explain(instance, day=None, now=None):
    from apps.intelligence.prediction.forecasts import is_trading_day
    from apps.strategies.reporting import strategy_ledger

    now = now or timezone.now()
    day = day or today(now)
    start, end = day_window(day)
    steps = []
    title = f"{instance.name} on {day:%d %b %Y}"
    link = f"/strategies/{instance.pk}?tab=ledger"
    indian = instance.instrument.currency == "INR"
    if indian and not is_trading_day(day):
        steps.append(_step("Market open", STOP, "The Indian market was closed on this day"))
        return _result(title, steps, link, now)
    if day == today(now):
        if indian and now < start + timedelta(hours=9, minutes=15):
            steps.append(_step("Market open", STOP, "The market has not opened yet. It opens at 09:15 IST"))
            return _result(title, steps, link, now)
        steps.append(_switches(instance))
        if indian:
            zerodha = [c for c in broker(now)["data"]["connections"] if c["broker"] == "Zerodha"]
            if zerodha and not any(c["ready"] for c in zerodha):
                steps.append(_step("Broker ready", STOP, "Today's Zerodha login is missing" if any(c["login_needed"] for c in zerodha) else "Zerodha is not connected"))
    else:
        steps.append(_step("Switched on", UNKNOWN, "We only know whether the strategy is on now, not whether it was on that day"))
    rows = [r for r in strategy_ledger(instance) if r["time"] and start <= r["time"] < end]
    decision, entry = _decisions(rows)
    steps.append(decision)
    if entry is not None:
        steps += _orders(instance, start, end)
    return _result(title, steps, link, now)


def _result(title, steps, link, now):
    """The answer. When the strategy did check the market that day, what it found counts more than a switch that is off now."""
    stops = [s for s in steps if s["state"] == STOP]
    if any(s.get("checks") for s in steps):
        stops = [s for s in stops if s["step"] not in ("Switched on", "Broker ready")]
    traded = any(s["step"] == "Broker" and s["state"] == OK for s in steps)
    if traded:
        answer, stopped = "It traded", None
    elif stops:
        answer, stopped = stops[0]["text"], stops[0]["step"]
    else:
        answer, stopped = steps[-1]["text"], None
    return fact(title, {"traded": traded, "answer": answer, "stopped_at": stopped, "steps": steps},
                source="Decision ledger, risk checks and orders", link=link, as_of=now)


def for_day(day=None, now=None):
    """All switched-on strategies, or every strategy when none is on."""
    from apps.strategies.models import StrategyInstance

    rows = StrategyInstance.objects.select_related("instrument", "definition").order_by("pk")
    picked = list(rows.filter(enabled=True)[:8]) or list(rows.order_by("-updated_at")[:3])
    return [explain(instance, day, now) for instance in picked]
