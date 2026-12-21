import hashlib
import json
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.allocation.models import (
    PortfolioTargetCoordination,
    PortfolioTargetSnapshot,
    RebalanceRun,
)
from apps.execution.modes import execution_mode_for_portfolio
from apps.market_streams.models import InstrumentMarketState
from apps.oms.models import Order, OrderIntent
from apps.portfolios.models import PortfolioPosition, TradingPortfolio
from apps.reconciliation.models import ReconciliationRun
from apps.risk.models import PreTradeRiskPolicy, pretrade_defaults_for
from apps.strategies.models import (
    StrategyAllocation,
    StrategyAttributedPosition,
    StrategyTarget,
)


D = Decimal
ACTIVE_REBALANCE_STATUSES = {"QUEUED", "CALCULATING", "INTENTS_CREATED", "EXECUTING"}
ACTIVE_ORDER_STATUSES = {
    "CREATED",
    "RISK_APPROVED",
    "QUEUED",
    "BROKER_BLOCKED",
    "SUBMITTED",
    "ACKNOWLEDGED",
    "PARTIALLY_FILLED",
    "CANCEL_PENDING",
    "UNKNOWN",
}
RESERVED_INTENT_STATUSES = {"PENDING", "RISK_APPROVED", "SUBMITTING", "QUEUED"}


def _decimal(value):
    return D(str(value or 0))


def entry_target_is_from_expired_wait(metadata, timeframe, window_start, window_end, now):
    """A locked option ENTRY target built from a bar whose quote wait has expired (O2). Exits are never rejected."""
    from apps.strategies.evaluation_jobs import option_entry_wait_expired

    if not metadata.get("lifecycle_locked") or metadata.get("exit"):
        return False
    return option_entry_wait_expired(timeframe, window_start, window_end, now)


def _target_is_stale_entry(target, instance, now):
    if not target.metadata.get("lifecycle_locked") or target.metadata.get("exit"):
        return False
    job = target.run.evaluation_jobs.select_related("bar").first()
    if job is None:
        return False
    bar = job.bar
    if not entry_target_is_from_expired_wait(target.metadata, instance.timeframe, bar.window_start, bar.window_end, now):
        return False
    # An entry that already holds a position or has orders is in progress; the order lifecycle owns it.
    from apps.strategies.evaluation_jobs import _entry_order_exists, _holds_position

    return not _holds_position(instance.pk) and not _entry_order_exists(
        instance, [{"instrument_id": target.instrument_id}], bar.window_start,
    )


def _target_time(target):
    return target.signal_time or target.run.completed_at or target.created_at


def _target_freshness_time(target):
    # signal_time is exchange/event time and is intentionally delayed for an
    # IBKR delayed feed. Operational staleness starts when evaluation actually
    # completed, otherwise every valid delayed-paper target is born stale.
    return target.run.completed_at or target.created_at


def _stable_key(payload):
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _latest_targets(allocations):
    instance_ids = [allocation.strategy_instance_id for allocation in allocations]
    option_instance_ids = {
        allocation.strategy_instance_id
        for allocation in allocations
        if allocation.strategy_instance.definition.plugin_path
        == "apps.strategies.plugins.options.OptionStrategyPlugin"
    }
    selected = {}
    targets = list(
        StrategyTarget.objects.filter(
            strategy_instance_id__in=instance_ids,
            run__status="COMPLETED",
            status="ACTIVE",
        )
        .select_related("run", "strategy_version", "instrument")
        .order_by("strategy_instance_id", "pk")
    )
    # An option structure is all-or-nothing, so only the newest selection may be
    # acted on -- but "newest" means the newest run that actually produced
    # targets, not the newest run. Pinning to the latest run overall orphaned a
    # live selection as soon as any later evaluation completed without
    # producing targets, which is what every HOLD does: at a one-minute
    # timeframe the entry targets went stale about sixty seconds after they were
    # written, before the coordinator could ever turn them into orders.
    latest_option_runs = {}
    for target in targets:
        if target.strategy_instance_id not in option_instance_ids:
            continue
        instance_id = target.strategy_instance_id
        key = (_target_time(target), target.created_at, target.pk)
        best = latest_option_runs.get(instance_id)
        if best is None or key > best[1]:
            latest_option_runs[instance_id] = (target.run_id, key)
    latest_option_runs = {
        instance_id: run_id for instance_id, (run_id, _) in latest_option_runs.items()
    }
    for target in targets:
        if (
            target.strategy_instance_id in option_instance_ids
            and target.run_id != latest_option_runs.get(target.strategy_instance_id)
        ):
            continue
        identity = (target.strategy_instance_id, target.instrument_id)
        prior = selected.get(identity)
        target_key = (_target_time(target), target.created_at, target.pk)
        prior_key = (_target_time(prior), prior.created_at, prior.pk) if prior else None
        if prior_key is None or target_key > prior_key:
            selected[identity] = target
    grouped = {}
    for (instance_id, _), target in selected.items():
        grouped.setdefault(instance_id, []).append(target)
    return grouped


def _lifecycle(instance):
    if instance.kill_switch or instance.state == "KILLED":
        return "KILLED"
    if instance.state == "FLATTEN_REQUESTED":
        return "FLATTEN_REQUESTED"
    if instance.state == "PAUSED":
        return "PAUSED"
    if instance.state == "ERROR":
        return "ERROR"
    if instance.state in {
        "ACTIVATING",
        "SUBSCRIBING",
        "WARMING_UP",
        "READY_WAITING_FOR_LIVE_BAR",
        "BLOCKED",
    }:
        return instance.state
    if instance.state == "DISABLED":
        return "DISABLED"
    if not instance.enabled:
        return "DISABLED"
    return "ACTIVE"


def _lifecycle_policy(instance, lifecycle):
    configuration = instance.risk_policy.configuration if instance.risk_policy_id else {}
    if lifecycle == "FLATTEN_REQUESTED":
        return "FLATTEN"
    if lifecycle == "KILLED":
        return str(configuration.get("killed_behavior", "HOLD")).upper()
    if lifecycle == "ERROR":
        return str(configuration.get("error_behavior", "HOLD")).upper()
    if lifecycle in {
        "PAUSED",
        "DISABLED",
        "ACTIVATING",
        "SUBSCRIBING",
        "WARMING_UP",
        "READY_WAITING_FOR_LIVE_BAR",
        "BLOCKED",
    }:
        return str(configuration.get(f"{lifecycle.lower()}_behavior", "HOLD")).upper()
    return "TARGET"


def _prices(portfolio, instrument_ids, supplied):
    prices = {
        int(key):_decimal(value)
        for key,value in (supplied or {}).items()
        if not str(key).startswith("lot:")
    }
    states = {
        state.instrument_id: state
        for state in InstrumentMarketState.objects.filter(instrument_id__in=instrument_ids)
    }
    execution_mode=execution_mode_for_portfolio(portfolio)
    for instrument_id, state in states.items():
        if state.is_execution_usable(execution_mode=execution_mode) and state.reference_price:
            prices[instrument_id] = _decimal(state.reference_price)
    return prices


def _target_price_instruments(allocations, latest):
    instrument_ids = set()
    for allocation in allocations:
        instance = allocation.strategy_instance
        targets = latest.get(instance.pk, [])
        lifecycle = _lifecycle(instance)
        behavior = _lifecycle_policy(instance, lifecycle)
        if lifecycle == "WARMING_UP" and targets:
            behavior = "TARGET"
        if targets and (
            behavior == "TARGET" or lifecycle == "FLATTEN_REQUESTED"
        ):
            instrument_ids.update(target.instrument_id for target in targets)
    return instrument_ids


def _order_policy_snapshot(allocations, contributions_by_instrument):
    by_instance = {allocation.strategy_instance_id: allocation for allocation in allocations}
    result = {}
    for instrument_id, contributions in contributions_by_instrument.items():
        eligible = sorted(
            (
                by_instance[item["strategy_instance_id"]]
                for item in contributions
                if item["strategy_instance_id"] in by_instance
            ),
            key=lambda allocation: (allocation.priority, allocation.strategy_instance_id),
        )
        selected = next(
            (
                allocation.strategy_instance.order_policy
                for allocation in eligible
                if allocation.strategy_instance.order_policy_id
            ),
            None,
        )
        result[str(instrument_id)] = {
            "owner_strategy_instance_id": next(
                (
                    allocation.strategy_instance_id
                    for allocation in eligible
                    if selected
                    and allocation.strategy_instance.order_policy_id == selected.pk
                ),
                None,
            ),
            "order_type": selected.order_type if selected else "MKT",
            "time_in_force": selected.time_in_force if selected else "DAY",
            "limit_offset_bps": str(selected.limit_offset_bps) if selected else "0",
            "selection_rule": "LOWEST_ALLOCATION_PRIORITY_THEN_STRATEGY_ID",
        }
    return result


def _strategy_limit_error(instance, target, capital, price):
    policy = instance.risk_policy
    if not policy or not policy.enabled:
        return ""
    weight = _decimal(target.target_weight)
    if abs(weight) > _decimal(policy.maximum_weight):
        return "STRATEGY_MAXIMUM_WEIGHT"
    quantity = (
        abs(_decimal(target.target_quantity))
        if target.target_quantity is not None
        else (abs(weight) * capital / price if price > 0 else D(0))
    )
    multiplier = _decimal(getattr(target.instrument, "multiplier", 1)) or D(1)
    notional = (
        abs(_decimal(target.target_value))
        if target.target_value is not None
        else quantity * price * multiplier
    )
    if quantity > _decimal(policy.maximum_quantity):
        return "STRATEGY_MAXIMUM_QUANTITY"
    if notional > _decimal(policy.maximum_notional):
        return "STRATEGY_MAXIMUM_NOTIONAL"
    if (weight < 0 or target.direction == "SHORT" or _decimal(target.target_quantity) < 0) and not policy.allow_short:
        return "STRATEGY_SHORT_NOT_ALLOWED"
    return ""


@transaction.atomic
def _option_entry_collateral_rejections(contributions, *, account, portfolio, reference_prices):
    """Hold back option entries the account cannot fund in full, before any leg is bought.

    The pre-trade risk engine checks a short leg's collateral only after its protective long legs have
    filled. With several short-premium strategies sharing one account, a later strategy could buy its wings
    and then have its shorts held for cash, leaving it with only the wings it paid for. This estimates the
    whole new structure the same way (short legs: wing width x quantity x multiplier, or strike x quantity x
    multiplier without a same-strategy wing; long legs: premium) and, in allocation priority order, holds
    back a strategy whose structure does not fit the cash left after active reservations. Exits and
    strategies that are not opening anything are never touched.
    """
    from apps.instruments.models import Instrument
    from apps.risk.models import CapitalReservation
    from apps.risk.services import _contract_multiplier

    if not getattr(settings, "PORTFOLIO_OPTION_ENTRY_COLLATERAL_CHECK", True):
        return []
    if not getattr(settings, "OPTION_PRETRADE_RISK_ENABLED", True):
        return []  # option pre-trade risk is switched off; do not add a check it would not make
    by_strategy = {}
    for row in contributions:
        metadata = row.get("target_metadata") or {}
        if not metadata.get("option_strategy") or metadata.get("exit"):
            continue
        by_strategy.setdefault(int(row["strategy_instance_id"]), []).append(row)
    if not by_strategy:
        return []
    instruments = Instrument.objects.select_related("option_contract").in_bulk(
        {int(row["instrument_id"]) for rows in by_strategy.values() for row in rows}
    )
    reserved = sum((
        _decimal(amount) for amount in CapitalReservation.objects.filter(
            account=account, status__in=["ACTIVE", "CONSUMED"]
        ).values_list("amount", flat=True)
    ), D(0))
    budget = _decimal(account.available_cash) * (D(1) - _decimal(portfolio.cash_buffer_pct)) - reserved
    rejections = []
    for strategy_instance_id, rows in by_strategy.items():
        legs = []
        for row in rows:
            instrument = instruments.get(int(row["instrument_id"]))
            contract = getattr(instrument, "option_contract", None) if instrument else None
            if contract is None:
                continue
            legs.append((row, instrument, contract, _decimal(row.get("desired_attributed_quantity")),
                         _decimal(row.get("attributed_quantity"))))
        required = D(0)
        for row, instrument, contract, desired, current in legs:
            multiplier = _contract_multiplier(instrument)
            if desired > 0 and desired > current:
                required += (desired - max(current, D(0))) * reference_prices.get(instrument.pk, D(0)) * multiplier
                continue
            opening_short = max(-desired - max(-current, D(0)), D(0)) if desired < 0 else D(0)
            if not opening_short:
                continue
            wings = [
                other_contract for _row, _instrument, other_contract, other_desired, _current in legs
                if other_desired > 0 and other_contract.right == contract.right
                and other_contract.expiration == contract.expiration
                and other_contract.underlying_conid == contract.underlying_conid
                and ((contract.right == "P" and other_contract.strike < contract.strike)
                     or (contract.right == "C" and other_contract.strike > contract.strike))
            ]
            if (row.get("target_metadata") or {}).get("option_strategy") != "CASH_SECURED_PUT" and wings:
                nearest = min(wings, key=lambda item: abs(item.strike - contract.strike))
                per_contract = abs(_decimal(nearest.strike) - _decimal(contract.strike)) * multiplier
            else:
                per_contract = _decimal(contract.strike) * multiplier
            required += opening_short * per_contract
        if required <= 0:
            continue
        if required > budget:
            rejections.append({
                "strategy_instance_id": strategy_instance_id,
                "reason": "INSUFFICIENT_OPTION_COLLATERAL",
                "detail": "The new option structure needs more cash than is left after other strategies' "
                          "reservations; no leg was sent",
                "required_collateral": str(required), "available_cash": str(max(budget, D(0))),
            })
            continue
        budget -= required
    return rejections


def _isolate_rejections(rejected, *, allocations, latest, attributed, contributions, active_orders, reserved_intents):
    """Freeze only what a rejection touches instead of the whole portfolio.

    Every strategy in a portfolio shares one target snapshot, and any rejected
    input used to reject the snapshot outright: one strategy's stale target or
    one leg's missing price stopped every other strategy's orders, exits
    included (seen 12 Nov 2026 with two strategies; with five the odds grow).

    The frozen set is closed over shared contracts: a rejected strategy freezes
    every contract it holds, targets or has an order on, and any strategy that
    touches a frozen contract is frozen with it. A frozen contract is left out
    of the plan entirely, so neither its own nor anyone else's quantity on it
    trades this round, and a multi-leg structure is never half-traded. Returns
    `(frozen_strategy_ids, frozen_instrument_ids)`, or `None` when nothing can
    proceed (everything frozen, or a rejection that names neither a strategy
    nor a contract) -- then the snapshot is rejected exactly as before.
    """
    touches = {}
    def touch(strategy_id, instrument_id):
        if strategy_id is not None and instrument_id is not None:
            touches.setdefault(int(strategy_id), set()).add(int(instrument_id))
    # A stake is something that can trade: a target, a held quantity, a
    # working order or a reserved intent. A flat strategy's zero-quantity HOLD
    # row on its underlying is not one -- counting it would link every NIFTY
    # strategy through the index and freeze them all together.
    for allocation in allocations:
        instance = allocation.strategy_instance
        touches.setdefault(instance.pk, set())
        for target in latest.get(instance.pk, []):
            touch(instance.pk, target.instrument_id)
    for row in attributed:
        touch(row.strategy_instance_id, row.instrument_id)
    for row in contributions:
        if _decimal(row.get("desired_attributed_quantity")) or _decimal(row.get("attributed_quantity")):
            touch(row["strategy_instance_id"], row["instrument_id"])
    for order in active_orders:
        touch(getattr(order.intent, "strategy_instance_id", None), order.intent.instrument_id)
    for intent in reserved_intents:
        touch(getattr(intent, "strategy_instance_id", None), intent.instrument_id)

    frozen_strategies, frozen_instruments = set(), set()
    for item in rejected:
        if item.get("strategy_instance_id") is not None:
            frozen_strategies.add(int(item["strategy_instance_id"]))
        elif item.get("instrument_id") is not None:
            frozen_instruments.add(int(item["instrument_id"]))
        else:
            return None
    changed = True
    while changed:
        changed = False
        for strategy_id, instruments in touches.items():
            if strategy_id in frozen_strategies:
                if not instruments <= frozen_instruments:
                    frozen_instruments |= instruments
                    changed = True
            elif instruments & frozen_instruments:
                frozen_strategies.add(strategy_id)
                changed = True
    if set(touches) and set(touches) <= frozen_strategies:
        return None
    return frozen_strategies, frozen_instruments


def build_portfolio_target_snapshot(portfolio, *, logical_time=None, prices=None):
    portfolio = (
        TradingPortfolio.objects.select_for_update(of=("self",))
        .select_related("account", "gateway_session")
        .get(pk=portfolio.pk)
    )
    execution_mode = execution_mode_for_portfolio(portfolio)
    account = portfolio.account
    account_nav = _decimal(account.net_liquidation)
    portfolio_nav = account_nav
    available_cash = _decimal(account.available_cash)
    allocations = list(
        StrategyAllocation.objects.filter(portfolio=portfolio)
        .select_related(
            "strategy_instance__definition",
            "strategy_instance__risk_policy",
            "strategy_instance__order_policy",
        )
        .order_by("priority", "strategy_instance_id")
    )
    latest = _latest_targets(allocations)
    # A flat attributed row (quantity 0) is history, not exposure: a closed or
    # expired leg keeps its row for P&L, but its contract may never quote again.
    # Every use below sums quantities, so dropping it changes no number -- it
    # only stops one dead contract's missing price from rejecting the snapshot
    # for every strategy in the portfolio (MISSING_REFERENCE_PRICE).
    attributed = list(
        StrategyAttributedPosition.objects.filter(portfolio=portfolio)
        .exclude(quantity=0)
        .select_related("strategy_instance", "instrument")
    )
    positions = list(
        PortfolioPosition.objects.filter(portfolio=portfolio).select_related("instrument")
    )
    active_orders = list(
        Order.objects.filter(
            intent__portfolio=portfolio,
            status__in=ACTIVE_ORDER_STATUSES,
        ).select_related("intent")
    )
    # Only intents that have not produced an order yet reserve exposure. Once an
    # order exists it is counted as an active order above or, when terminal,
    # through the position its fills produced. An automatic intent keeps its
    # QUEUED operation status after its order fills, so counting it again would
    # double the filled quantity and make the next rebalance trade it back.
    # An unsent intent of a rebalance that has already ended will never be sent, so it reserves nothing.
    # Counting it offset the real position: run 239's unsent BUY of a short call made the next Flatten treat
    # that short as covered (projected 0) and sell its protection while it stayed open (17 Nov).
    reserved_intents = list(
        OrderIntent.objects.filter(
            portfolio=portfolio,
            operation_status__in=RESERVED_INTENT_STATUSES,
            order__isnull=True,
        )
        .filter(Q(rebalance__isnull=True) | Q(rebalance__status__in=ACTIVE_REBALANCE_STATUSES))
        .select_related("instrument", "capital_reservation")
    )
    price_instrument_ids = {
        *[row.instrument_id for row in attributed],
        *_target_price_instruments(allocations, latest),
        *[order.intent.instrument_id for order in active_orders],
        *[intent.instrument_id for intent in reserved_intents],
    }
    instrument_ids = {
        *price_instrument_ids,
        *[position.instrument_id for position in positions],
    }
    reference_prices = _prices(portfolio, price_instrument_ids, prices)
    now = timezone.now()
    max_age = int(getattr(settings, "PORTFOLIO_TARGET_MAX_AGE_SECONDS", 900))
    logical_evaluation_time = logical_time or max(
        (_target_time(target) for targets in latest.values() for target in targets),
        default=now,
    )
    target_ages = []
    rejected = [
        {
            "instrument_id": instrument_id,
            "reason": "MISSING_REFERENCE_PRICE",
        }
        for instrument_id in sorted(price_instrument_ids - set(reference_prices))
    ]
    contributions = []
    contributions_by_instrument = {}
    net_targets = {}
    net_target_quantities = {}
    exact_quantity_instruments = set()
    source_runs = set()
    strategy_versions = {}
    attributed_by_instance = {}
    for row in attributed:
        attributed_by_instance.setdefault(row.strategy_instance_id, []).append(row)

    for allocation in allocations:
        instance = allocation.strategy_instance
        if instance.execution_mode != execution_mode:
            rejected.append({
                "strategy_instance_id": instance.pk, "reason": "STRATEGY_GATEWAY_MODE_MISMATCH",
                "strategy_mode": instance.execution_mode, "gateway_mode": execution_mode,
            })
            continue
        lifecycle = _lifecycle(instance)
        behavior = _lifecycle_policy(instance, lifecycle)
        targets = latest.get(instance.pk, [])
        if lifecycle == "WARMING_UP" and targets:
            behavior = "TARGET"
        version = instance.versions.filter(version=instance.version).first()
        strategy_versions[str(instance.pk)] = version.pk if version else None
        if behavior == "TARGET" and not targets:
            behavior = "HOLD"

        if behavior == "TARGET":
            for target in targets:
                event_time = _target_time(target)
                freshness_time = _target_freshness_time(target)
                age = max((now - freshness_time).total_seconds(), 0)
                target_ages.append({
                    "strategy_instance_id": instance.pk, "target_id": target.pk,
                    "event_time": event_time.isoformat(), "freshness_time": freshness_time.isoformat(),
                    "age_seconds": age,
                    "lifecycle_locked": bool(target.metadata.get("lifecycle_locked")),
                })
                if not version or target.strategy_version_id != version.pk:
                    rejected.append({"strategy_instance_id":instance.pk,"target_id":target.pk,"reason":"INACTIVE_STRATEGY_VERSION"})
                    continue
                if target.execution_mode != execution_mode:
                    rejected.append({
                        "strategy_instance_id":instance.pk,"target_id":target.pk,
                        "reason":"TARGET_GATEWAY_MODE_MISMATCH","target_mode":target.execution_mode,
                        "gateway_mode":execution_mode,
                    })
                    continue
                if _target_is_stale_entry(target, instance, now):
                    rejected.append({"strategy_instance_id":instance.pk,"target_id":target.pk,"reason":"STALE_TARGET_PREVIOUS_SESSION"})
                    continue
                if age > max_age and not target.metadata.get("lifecycle_locked"):
                    rejected.append({"strategy_instance_id":instance.pk,"target_id":target.pk,"reason":"STALE_TARGET","age_seconds":age})
                    continue
                price = reference_prices.get(target.instrument_id, D(0))
                if price <= 0:
                    continue
                capital = (
                    _decimal(instance.allocated_capital)
                    if _decimal(instance.allocated_capital) > 0
                    else account_nav * _decimal(allocation.weight)
                )
                limit_error = _strategy_limit_error(instance,target,capital,price)
                if limit_error:
                    rejected.append({"strategy_instance_id":instance.pk,"target_id":target.pk,"reason":limit_error})
                    continue
                capital_share = capital / account_nav if account_nav > 0 else D(0)
                contract_multiplier = _decimal(target.instrument.multiplier) or D(1)
                if target.target_quantity is not None or target.target_type in {"QUANTITY", "FLAT"}:
                    exact_quantity_instruments.add(target.instrument_id)
                    desired_attributed_quantity = _decimal(target.target_quantity)
                    if target.target_type == "FLAT":
                        desired_attributed_quantity = D(0)
                    effective_weight = (
                        desired_attributed_quantity * price * contract_multiplier / account_nav
                        if account_nav > 0 else D(0)
                    )
                elif target.target_value is not None or target.target_type == "VALUE":
                    desired_attributed_quantity = _decimal(target.target_value) / (price * contract_multiplier)
                    effective_weight = _decimal(target.target_value) / account_nav if account_nav > 0 else D(0)
                else:
                    effective_weight = _decimal(target.target_weight) * capital_share
                    desired_attributed_quantity = effective_weight * account_nav / (price * contract_multiplier)
                current_attributed_quantity = sum((
                    _decimal(row.quantity) for row in attributed_by_instance.get(instance.pk, [])
                    if row.instrument_id == target.instrument_id
                ), D(0))
                contribution = {
                    "strategy_instance_id":instance.pk,"strategy_version_id":version.pk,
                    "strategy_version":version.version,"strategy_run_id":target.run_id,
                    "target_id":target.pk,"instrument_id":target.instrument_id,
                    "event_time":event_time.isoformat(),"age_seconds":age,"lifecycle":lifecycle,
                    "lifecycle_policy":behavior,"target_type":target.target_type,
                    "target_weight":str(target.target_weight),
                    "target_quantity":str(target.target_quantity) if target.target_quantity is not None else None,
                    "target_metadata":target.metadata,"contract_multiplier":str(contract_multiplier),
                    "capital_share":str(capital_share),"effective_weight":str(effective_weight),
                    "attributed_quantity":str(current_attributed_quantity),
                    "desired_attributed_quantity":str(desired_attributed_quantity),
                    "strategy_trade_delta":str(desired_attributed_quantity-current_attributed_quantity),
                    "risk_result":"APPROVED",
                }
                source_runs.add(target.run_id)
                contributions.append(contribution)
                contributions_by_instrument.setdefault(target.instrument_id,[]).append(contribution)
                net_targets[target.instrument_id]=net_targets.get(target.instrument_id,D(0))+effective_weight
                net_target_quantities[target.instrument_id]=net_target_quantities.get(target.instrument_id,D(0))+desired_attributed_quantity
            continue

        lifecycle_targets = {target.instrument_id: target for target in targets}
        lifecycle_exact = getattr(settings, "PORTFOLIO_LIFECYCLE_EXACT_QUANTITY", True)
        if lifecycle == "FLATTEN_REQUESTED":
            if not targets:
                rejected.append({"strategy_instance_id":instance.pk,"reason":"MISSING_FLATTEN_TARGET"})
                continue
            invalid = False
            for target in targets:
                event_time = _target_time(target)
                freshness_time = _target_freshness_time(target)
                age = max((now-freshness_time).total_seconds(),0)
                target_ages.append({
                    "strategy_instance_id":instance.pk,"target_id":target.pk,
                    "event_time":event_time.isoformat(),"freshness_time":freshness_time.isoformat(),
                    "age_seconds":age,
                })
                if not version or target.strategy_version_id != version.pk:
                    rejected.append({"strategy_instance_id":instance.pk,"target_id":target.pk,"reason":"INACTIVE_STRATEGY_VERSION"});invalid=True
                elif age > max_age and not (lifecycle_exact and (target.metadata or {}).get("operator")):
                    # An operator's flatten is a standing instruction until the strategy is flat, not a market
                    # signal that loses meaning with age; letting it expire left the position open silently.
                    rejected.append({"strategy_instance_id":instance.pk,"target_id":target.pk,"reason":"STALE_TARGET","age_seconds":age});invalid=True
                else:
                    source_runs.add(target.run_id)
            if invalid:
                continue

        rows = attributed_by_instance.get(instance.pk, [])
        if behavior not in {"HOLD", "FLATTEN"}:
            rejected.append({"strategy_instance_id":instance.pk,"reason":f"INVALID_{lifecycle}_POLICY","policy":behavior})
            continue
        for row in rows or [None]:
            instrument_id = row.instrument_id if row else instance.instrument_id
            instrument = row.instrument if row else instance.instrument
            lifecycle_target = lifecycle_targets.get(instrument_id)
            price = reference_prices.get(instrument_id,D(0))
            quantity = _decimal(row.quantity) if row and behavior == "HOLD" else D(0)
            contract_multiplier = _decimal(instrument.multiplier) or D(1)
            effective_weight = quantity*price*contract_multiplier/account_nav if account_nav>0 else D(0)
            current_attributed_quantity = _decimal(row.quantity) if row else D(0)
            metadata = dict(lifecycle_target.metadata or {}) if lifecycle_target else {}
            if lifecycle_exact:
                # HOLD keeps and FLATTEN zeroes exactly the strategy-attributed contracts: an exact quantity, never a
                # weight. As a weight, a flatten fell under the drift threshold (small legs skipped), went through the
                # stock ADV sizer (options have no ADV -> zero quantity, rejected) and lost the option staging.
                exact_quantity_instruments.add(instrument_id)
                if behavior == "FLATTEN" and instrument.asset_class == "OPT":
                    # Close like the automatic option exit: buy back shorts first, then sell the protection.
                    metadata = {**metadata, "option_strategy": metadata.get("option_strategy") or instance.definition.key,
                                "exit": True}
            contribution = {
                "strategy_instance_id":instance.pk,"strategy_version_id":version.pk if version else None,
                "strategy_version":version.version if version else instance.version,
                "strategy_run_id":lifecycle_target.run_id if lifecycle_target else None,
                "target_id":lifecycle_target.pk if lifecycle_target else None,"instrument_id":instrument_id,
                "event_time":_target_time(lifecycle_target).isoformat() if lifecycle_target else logical_evaluation_time.isoformat(),
                "age_seconds":0,"lifecycle":lifecycle,"lifecycle_policy":behavior,
                "target_type":lifecycle_target.target_type if lifecycle_target else "HOLD",
                "target_weight":None,"target_quantity":str(quantity),
                "target_metadata":metadata,
                "contract_multiplier":str(contract_multiplier),"capital_share":None,
                "effective_weight":str(effective_weight),"attributed_quantity":str(current_attributed_quantity),
                "desired_attributed_quantity":str(quantity),
                "strategy_trade_delta":str(quantity-current_attributed_quantity),"risk_result":"APPROVED",
            }
            contributions.append(contribution)
            contributions_by_instrument.setdefault(instrument_id,[]).append(contribution)
            net_targets[instrument_id]=net_targets.get(instrument_id,D(0))+effective_weight
            net_target_quantities[instrument_id]=net_target_quantities.get(instrument_id,D(0))+quantity

    # Exact option quantities describe strategy-attributed exposure. Preserve
    # any manual/external holding in the same contract instead of treating it
    # as part of the strategy target and accidentally liquidating or crossing it.
    position_by_instrument = {position.instrument_id: position for position in positions}
    attributed_totals = {}
    for row in attributed:
        attributed_totals[row.instrument_id] = (
            attributed_totals.get(row.instrument_id, D(0)) + _decimal(row.quantity)
        )
    for instrument_id in exact_quantity_instruments:
        position = position_by_instrument.get(instrument_id)
        external_quantity = (
            _decimal(position.quantity) if position else D(0)
        ) - attributed_totals.get(instrument_id, D(0))
        net_target_quantities[instrument_id] += external_quantity
        if external_quantity:
            price = reference_prices.get(instrument_id, D(0))
            multiplier = _decimal(
                position.instrument.multiplier if position else 1
            ) or D(1)
            net_targets[instrument_id] = net_targets.get(instrument_id, D(0)) + (
                external_quantity * price * multiplier / account_nav
                if account_nav > 0 else D(0)
            )

    if account_nav > 0:
        rejected = [*rejected, *_option_entry_collateral_rejections(
            contributions, account=account, portfolio=portfolio, reference_prices=reference_prices,
        )]

    isolation = None
    if rejected and account_nav > 0 and getattr(settings, "PORTFOLIO_TARGET_STRATEGY_ISOLATION", True):
        isolation = _isolate_rejections(
            rejected, allocations=allocations, latest=latest, attributed=attributed,
            contributions=contributions, active_orders=active_orders, reserved_intents=reserved_intents,
        )
    if isolation is not None:
        frozen_strategies, frozen_instruments = isolation
        contributions = [row for row in contributions if int(row["instrument_id"]) not in frozen_instruments]
        for instrument_id in frozen_instruments:
            contributions_by_instrument.pop(instrument_id, None)
            net_targets.pop(instrument_id, None)
            net_target_quantities.pop(instrument_id, None)
            exact_quantity_instruments.discard(instrument_id)
        rejected = [*rejected, {
            "reason": "ISOLATED",
            "detail": "Only these strategies and contracts were held back; the rest of the portfolio proceeds",
            "strategy_instance_ids": sorted(frozen_strategies),
            "instrument_ids": sorted(frozen_instruments),
        }]

    signed_open = {}
    open_orders = []
    for order in active_orders:
        remaining = max(_decimal(order.quantity) - _decimal(order.filled_quantity), D(0))
        signed = remaining if order.intent.side == "BUY" else -remaining
        signed_open[order.intent.instrument_id] = (
            signed_open.get(order.intent.instrument_id, D(0)) + signed
        )
        open_orders.append(
            {
                "order_id": order.pk,
                "order_intent_id": order.intent_id,
                "instrument_id": order.intent.instrument_id,
                "side": order.intent.side,
                "status": order.status,
                "quantity": str(order.quantity),
                "filled_quantity": str(order.filled_quantity),
                "remaining_signed_quantity": str(signed),
            }
        )
    signed_reserved = {}
    exposure_reservations = []
    for intent in reserved_intents:
        signed = _decimal(intent.quantity) if intent.side == "BUY" else -_decimal(intent.quantity)
        signed_reserved[intent.instrument_id] = (
            signed_reserved.get(intent.instrument_id, D(0)) + signed
        )
        exposure_reservations.append(
            {
                "order_intent_id": intent.pk,
                "instrument_id": intent.instrument_id,
                "side": intent.side,
                "operation_status": intent.operation_status,
                "reserved_signed_quantity": str(signed),
                "capital_reservation_amount": (
                    str(intent.capital_reservation.amount)
                    if hasattr(intent, "capital_reservation")
                    else "0"
                ),
            }
        )
    position_map = {}
    position_by_instrument = {position.instrument_id: position for position in positions}
    for instrument_id in instrument_ids:
        filled = _decimal(
            position_by_instrument[instrument_id].quantity
            if instrument_id in position_by_instrument
            else 0
        )
        projected = (
            filled
            + signed_open.get(instrument_id, D(0))
            + signed_reserved.get(instrument_id, D(0))
        )
        position_map[str(instrument_id)] = {
            "filled_quantity": str(filled),
            "remaining_signed_broker_orders": str(
                signed_open.get(instrument_id, D(0))
            ),
            "reserved_signed_order_intents": str(
                signed_reserved.get(instrument_id, D(0))
            ),
            "projected_quantity": str(projected),
        }

    order_policy = _order_policy_snapshot(allocations, contributions_by_instrument)
    pre_trade, _ = PreTradeRiskPolicy.objects.get_or_create(
        portfolio=portfolio, defaults=pretrade_defaults_for(portfolio),
    )
    portfolio_limits = {
        "policy_id": pre_trade.pk,
        "version": pre_trade.version,
        "enabled": pre_trade.enabled,
        "maximum_order_quantity": str(pre_trade.maximum_order_quantity),
        "maximum_order_notional": str(pre_trade.maximum_order_notional),
    }
    reconciliation = (
        ReconciliationRun.objects.filter(
            broker_account=account,
            status="COMPLETED",
        )
        .order_by("-completed_at", "-pk")
        .first()
    )
    generation = str(reconciliation.pk) if reconciliation else ""
    status = "REJECTED" if (rejected and isolation is None) or account_nav <= 0 else "READY"
    payload = {
        "portfolio_id": portfolio.pk,
        "logical_evaluation_time": logical_evaluation_time.isoformat(),
        "source_strategy_runs": sorted(source_runs),
        "strategy_versions": strategy_versions,
        "target_contributions": contributions,
        "target_ages": target_ages,
        "net_targets": {str(key): str(value) for key, value in net_targets.items()},
        "net_target_quantities": {
            str(key): str(value)
            for key, value in net_target_quantities.items()
            if key in exact_quantity_instruments
        },
        "account_nav": str(account_nav),
        "portfolio_nav": str(portfolio_nav),
        "available_cash": str(available_cash),
        "current_positions": position_map,
        "open_orders": open_orders,
        "exposure_reservations": exposure_reservations,
        "reference_prices": {
            str(key): str(value) for key, value in reference_prices.items()
        },
        "broker_reconciliation_generation": generation,
        "execution_mode": execution_mode,
        "portfolio_order_policy": order_policy,
        "portfolio_risk_limits": portfolio_limits,
        "rejected_targets": rejected,
        "status": status,
    }
    idempotency_key = f"portfolio-target:{portfolio.pk}:{_stable_key(payload)}"
    snapshot, _ = PortfolioTargetSnapshot.objects.get_or_create(
        idempotency_key=idempotency_key,
        defaults={
            "portfolio": portfolio,
            "logical_evaluation_time": logical_evaluation_time,
            "source_strategy_runs": sorted(source_runs),
            "strategy_versions": strategy_versions,
            "target_contributions": contributions,
            "target_ages": target_ages,
            "net_targets": payload["net_targets"],
            "net_target_quantities": payload["net_target_quantities"],
            "account_nav": account_nav,
            "portfolio_nav": portfolio_nav,
            "available_cash": available_cash,
            "current_positions": position_map,
            "open_orders": open_orders,
            "exposure_reservations": exposure_reservations,
            "reference_prices": payload["reference_prices"],
            "broker_reconciliation_generation": generation,
            "execution_mode": execution_mode,
            "portfolio_order_policy": order_policy,
            "portfolio_risk_limits": portfolio_limits,
            "rejected_targets": rejected,
            "status": status,
        },
    )
    return snapshot


@transaction.atomic
def mark_portfolio_for_target_coordination(portfolio_id, *, logical_event_time=None):
    now = timezone.now()
    debounce_seconds = int(
        getattr(settings, "PORTFOLIO_TARGET_COORDINATION_DEBOUNCE_SECONDS", 2)
    )
    coordination, _ = PortfolioTargetCoordination.objects.select_for_update().get_or_create(
        portfolio_id=portfolio_id
    )
    active = RebalanceRun.objects.filter(
        portfolio_id=portfolio_id,
        automatic=True,
        status__in=ACTIVE_REBALANCE_STATUSES,
    ).first()
    if (
        active
        and logical_event_time
        and coordination.logical_event_time
        and logical_event_time <= coordination.logical_event_time
    ):
        return coordination
    coordination.needs_coordination = True
    coordination.requested_at = now
    coordination.logical_event_time = max(
        filter(
            None,
            [coordination.logical_event_time, logical_event_time],
        ),
        default=logical_event_time or now,
    )
    if active:
        coordination.pending_recalculation = True
        coordination.active_rebalance = active
        coordination.status = "ACTIVE"
    else:
        coordination.status = "PENDING"
        coordination.debounce_until = now + timedelta(seconds=debounce_seconds)
        coordination.next_attempt_at = coordination.debounce_until
        coordination.attempt_count = 0
    coordination.last_error = ""
    coordination.save()
    return coordination


@transaction.atomic
def coordinate_portfolio(portfolio_id):
    portfolio = (
        TradingPortfolio.objects.select_for_update(of=("self",))
        .select_related("account", "gateway_session")
        .get(pk=portfolio_id)
    )
    coordination, _ = PortfolioTargetCoordination.objects.select_for_update().get_or_create(
        portfolio=portfolio
    )
    active = (
        RebalanceRun.objects.filter(
            portfolio=portfolio,
            automatic=True,
            status__in=ACTIVE_REBALANCE_STATUSES,
        )
        .order_by("created_at")
        .first()
    )
    if active:
        if coordination.needs_coordination:
            coordination.pending_recalculation = True
        coordination.active_rebalance = active
        coordination.status = "ACTIVE"
        coordination.save()
        return active
    snapshot = build_portfolio_target_snapshot(
        portfolio,
        logical_time=coordination.logical_event_time,
    )
    coordination.last_snapshot = snapshot
    coordination.needs_coordination = False
    coordination.pending_recalculation = False
    if snapshot.status != "READY":
        coordination.status = "ERROR"
        coordination.last_error = "Portfolio target snapshot rejected one or more inputs"
        coordination.active_rebalance = None
        coordination.save()
        return snapshot
    from apps.rebalancing.services import plan_rebalance

    run = plan_rebalance(
        portfolio,
        "STRATEGY_TARGETS",
        f"rebalance:{snapshot.idempotency_key}",
        target_snapshot=snapshot,
        mode=snapshot.execution_mode,
        automatic=True,
    )
    if run.status in ACTIVE_REBALANCE_STATUSES:
        coordination.status = "ACTIVE"
        coordination.active_rebalance = run
    else:
        coordination.status = "IDLE"
        coordination.active_rebalance = None
    isolated = next((item for item in snapshot.rejected_targets if item.get("reason") == "ISOLATED"), None)
    coordination.last_error = (
        f"Held back strategies {isolated['strategy_instance_ids']} on contracts {isolated['instrument_ids']}; "
        "the rest of the portfolio proceeded" if isolated else ""
    )[:1000]
    coordination.save()
    return run


def process_target_coordination(limit=None):
    limit = int(limit or getattr(settings, "PORTFOLIO_TARGET_COORDINATION_BATCH_SIZE", 50))
    now = timezone.now()
    with transaction.atomic():
        rows = list(
            PortfolioTargetCoordination.objects.select_for_update(skip_locked=True)
            .filter(needs_coordination=True)
            .filter(Q(debounce_until__isnull=True) | Q(debounce_until__lte=now))
            .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
            .exclude(status="ACTIVE")
            .order_by("requested_at", "pk")[:limit]
        )
        portfolio_ids = [row.portfolio_id for row in rows]
        PortfolioTargetCoordination.objects.filter(pk__in=[row.pk for row in rows]).update(
            status="CLAIMED"
        )
    results = []
    for portfolio_id in portfolio_ids:
        try:
            result = coordinate_portfolio(portfolio_id)
            results.append({"portfolio_id": portfolio_id, "result_id": result.pk})
        except Exception as exc:
            with transaction.atomic():
                coordination=PortfolioTargetCoordination.objects.select_for_update().get(
                    portfolio_id=portfolio_id
                )
                coordination.attempt_count+=1
                base=int(getattr(
                    settings,"PORTFOLIO_TARGET_COORDINATION_RETRY_BASE_SECONDS",5
                ))
                maximum=int(getattr(
                    settings,"PORTFOLIO_TARGET_COORDINATION_RETRY_MAX_SECONDS",300
                ))
                delay=min(maximum,base*(2**max(0,coordination.attempt_count-1)))
                coordination.status="PENDING"
                coordination.needs_coordination=True
                coordination.next_attempt_at=timezone.now()+timedelta(seconds=delay)
                coordination.last_error=str(exc)[:1000]
                coordination.save(update_fields=[
                    "status","needs_coordination","attempt_count","next_attempt_at",
                    "last_error","updated_at",
                ])
            results.append(
                {
                    "portfolio_id": portfolio_id,
                    "error": str(exc)[:1000],
                    "retry_queued":True,
                    "retry_in_seconds":delay,
                }
            )
    return results


@transaction.atomic
def release_portfolio_coordination(run):
    if not run.automatic:
        return
    coordination = PortfolioTargetCoordination.objects.select_for_update().filter(
        portfolio_id=run.portfolio_id
    ).first()
    if not coordination:
        return
    if coordination.active_rebalance_id == run.pk:
        coordination.active_rebalance = None
    if coordination.pending_recalculation:
        coordination.needs_coordination = True
        coordination.pending_recalculation = False
        coordination.status = "PENDING"
        coordination.debounce_until = timezone.now()
    else:
        coordination.needs_coordination = False
        coordination.status = "IDLE"
    coordination.save()
