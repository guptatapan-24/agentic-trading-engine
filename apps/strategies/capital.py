"""Money needed to run each option strategy on a Zerodha paper account (margin plan phase M4).

Per option strategy instance, from its attributed legs and its latest selected structure:
* margin now: Zerodha's own figure for its held legs (Kite basket margin through the broker; the margin model only
  when Kite fails, and `source` says which);
* margin on expiry day if held (adds the 2 % ELM on each short option unit);
* stress peak: the margin model's worst case, scaled to Kite's level for the same legs;
* entry cash for the next entry of its structure (hedge first), from the latest selected structure at today's prices;
* recommended money (the larger of holding and entering, with the 10 % buffer) and the headroom in the account.

Every number is computed by the broker (`margins/basket/`), which has the live quotes; this module only builds the
baskets and adds the answers up. One broker command per request, whatever the number of strategies. Read-only.
"""

from datetime import datetime, timezone
from decimal import Decimal

from apps.broker_gateway.client import GatewayClient, GatewayError
from apps.instruments.models import Instrument

from .models import StrategyInstance
from .plugins import get_plugin

ZERO = Decimal("0.00")
CENT = Decimal("0.01")


class CapitalUnavailable(Exception):
    """The broker could not be asked (session down, command failed or timed out)."""


def client_for(session):
    return GatewayClient(session, require_commands=True)


def is_option_strategy(instance):
    return get_plugin(instance.definition).strategy_kind == "OPTIONS"


def _money(value):
    return None if value in (None, "") else Decimal(str(value)).quantize(CENT)


def _units(value):
    return format(Decimal(value).normalize(), "f")


def _held_legs(instance):
    legs, problems = [], []
    rows = instance.attributed_positions.exclude(quantity=0).select_related("instrument__broker_contract").order_by("pk")
    for row in rows:
        contract = getattr(row.instrument, "broker_contract", None)  # a missing one is an AttributeError
        if contract is None:
            problems.append(f"{row.instrument.symbol} has no broker contract")
            continue
        legs.append({"conid": int(contract.conid), "side": "BUY" if row.quantity > 0 else "SELL",
                     "quantity": _units(abs(row.quantity))})
    return legs, problems


def _entry_legs(instance, today):
    """The latest selected structure, sized as the option plugin sizes an entry (lots x lot size x ratio)."""
    selection = instance.option_selections.order_by("-observed_at", "-pk").first()
    if selection is None:
        return None, []
    if selection.expiration < today:
        return {"selection_id": selection.pk, "selected_strategy": selection.selected_strategy, "legs": [],
                "expired": True}, ["the last selected structure has expired; the next entry picks new strikes"]
    lots = Decimal(str(instance.parameters.get("lots", 1)))
    ids = [int(leg["instrument_id"]) for leg in selection.selected_legs]
    instruments = Instrument.objects.select_related("broker_contract").in_bulk(ids)
    legs, problems = [], []
    for leg in selection.selected_legs:
        instrument = instruments.get(int(leg["instrument_id"]))
        contract = getattr(instrument, "broker_contract", None) if instrument is not None else None
        conid = leg.get("conid") or (contract.conid if contract is not None else None)
        if instrument is None or not conid:
            problems.append(f"selected leg {leg.get('role')} has no broker contract")
            continue
        quantity = lots * Decimal(instrument.lot_size) * Decimal(str(leg.get("ratio", 1)))
        legs.append({"conid": int(conid), "side": str(leg["side"]).upper(), "quantity": _units(quantity)})
    return {"selection_id": selection.pk, "selected_strategy": selection.selected_strategy, "legs": legs,
            "expired": False}, problems


def _baskets_for(instance, today):
    held, problems = _held_legs(instance)
    entry, entry_problems = _entry_legs(instance, today)
    baskets = []
    if held:
        baskets.append({"key": f"held:{instance.pk}", "legs": held, "plan": True})
    if entry and entry["legs"]:
        baskets.append({"key": f"entry:{instance.pk}", "legs": entry["legs"], "plan": True})
    return held, entry, problems + entry_problems, baskets


def _plan_value(report, name):
    plan = (report or {}).get("plan") or {}
    return _money(plan.get(name))


def _strategy_row(instance, held, entry, problems, answers):
    held_report = answers.get(f"held:{instance.pk}") if held else None
    entry_report = answers.get(f"entry:{instance.pk}") if entry and entry["legs"] else None
    row = {"instance_id": instance.pk, "name": instance.name, "state": instance.state, "holding": bool(held),
           "legs": held, "next_entry": entry, "problems": problems, "note": "",
           "margin_now": None, "margin_expiry_day": None, "stress_peak": None, "entry_cash_next_entry": None,
           "recommended": None, "extra_needed": None,
           "held_answer": held_report, "entry_answer": entry_report}
    if held:
        row["source"] = (held_report or {}).get("source") or "unknown"
        if row["source"] != "unknown":
            row["margin_now"] = _plan_value(held_report, "margin_now") or _money(held_report.get("total"))
            row["margin_expiry_day"] = _plan_value(held_report, "margin_expiry_day")
            row["stress_peak"] = _plan_value(held_report, "stress_peak")
    elif entry_report is not None:
        row["source"] = entry_report.get("source") or "unknown"
        row["margin_now"] = ZERO
    else:
        row["source"] = "none"
        row["note"] = "No position and no selected structure yet"
        row["extra_needed"] = ZERO
        return row
    if entry_report is not None and entry_report.get("source") != "unknown":
        row["entry_cash_next_entry"] = _plan_value(entry_report, "entry_cash_hedge_first")
    held_need = _plan_value(held_report, "recommended_deposit") if held else None
    entry_need = _plan_value(entry_report, "recommended_deposit") if entry_report is not None else None
    if held and held_need is None:
        return row  # never guess a strategy's money from a partial answer
    needs = [value for value in (held_need, entry_need) if value is not None]
    if needs:
        row["recommended"] = max(needs)
        if row["margin_now"] is not None:
            row["extra_needed"] = max(ZERO, row["recommended"] - row["margin_now"])
    return row


def _account(client):
    account = client.finflock_account() or {}
    return {"cash": _money(account.get("cash")), "available_funds": _money(account.get("available_funds")),
            "margin_used": _money(account.get("margin_used")), "margin_source": account.get("margin_source") or "",
            "margin_breakdown": account.get("margin_breakdown") or {}}


def _ask(client, baskets):
    if not baskets:
        return {}
    try:
        return (client.basket_margin({"baskets": baskets}) or {}).get("baskets") or {}
    except (GatewayError, CapitalUnavailable) as exc:
        raise CapitalUnavailable(str(exc)) from None


def _today():
    from zoneinfo import ZoneInfo
    return datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Kolkata")).date()


def strategy_capital(instance, *, client=None):
    session = instance.portfolio.gateway_session
    if session is None:
        raise CapitalUnavailable("The strategy's portfolio has no broker session")
    client = client or client_for(session)
    held, entry, problems, baskets = _baskets_for(instance, _today())
    try:
        answers = _ask(client, baskets)
        account = _account(client)
    except GatewayError as exc:
        raise CapitalUnavailable(str(exc)) from None
    row = _strategy_row(instance, held, entry, problems, answers)
    available = account["available_funds"]
    headroom = (available - row["extra_needed"]) if available is not None and row["extra_needed"] is not None else None
    return {"strategy": row, "account": account, "headroom": headroom,
            "short": headroom is not None and headroom < 0, "as_of": datetime.now(timezone.utc).isoformat()}


def account_capital(session, *, client=None):
    client = client or client_for(session)
    instances = [item for item in StrategyInstance.objects.filter(portfolio__gateway_session=session)
                 .select_related("definition").order_by("pk") if is_option_strategy(item)]
    today = _today()
    plans = [(instance, *_baskets_for(instance, today)) for instance in instances]
    try:
        answers = _ask(client, [basket for *_rest, baskets in plans for basket in baskets])
        account = _account(client)
    except GatewayError as exc:
        raise CapitalUnavailable(str(exc)) from None
    try:
        drift = client.margin_drift()
    except Exception:  # noqa: BLE001 -- the drift summary is advisory
        drift = None
    rows = [_strategy_row(instance, held, entry, problems, answers)
            for instance, held, entry, problems, _baskets in plans]
    totals = {name: sum((row[name] for row in rows if row[name] is not None), ZERO)
              for name in ("margin_now", "margin_expiry_day", "recommended", "extra_needed")}
    totals["unknown"] = sum(1 for row in rows if row["source"] == "unknown")
    available, cash = account["available_funds"], account["cash"]
    headroom = available - totals["extra_needed"] if available is not None else None
    return {"strategies": rows, "totals": totals, "account": account, "headroom": headroom,
            "cash_cover": cash - totals["recommended"] if cash is not None else None,
            "short": headroom is not None and headroom < 0, "drift": drift,
            "as_of": datetime.now(timezone.utc).isoformat()}
