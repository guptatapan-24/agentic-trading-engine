"""Read models for the strategy detail screen: decision ledger, trade points,
ATR boundary and strategy-scoped running P&L.

Everything here is derived from facts that are already persisted -- each
`StrategyRun` keeps the exact option context it was evaluated against, every
entry keeps its `OptionSelectionSnapshot`, and every fill is attributed to the
strategies that asked for it. Nothing is recomputed from live market data, so
the ledger shows what the engine actually saw on each bar.
"""
from collections import defaultdict
from datetime import timezone as datetime_timezone
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import OptionSelectionSnapshot, SessionBand
from .option_analytics import band_engine
from .option_analytics.session_band import band_k

LEDGER_LIMIT = 500
# Option-context statuses of a bar that is managing an open structure.
HOLD_STATUSES = {"HOLDING", "SOFT_EXIT", "LOCKED_POSITION", "EXIT_GATE_EXIT"}
ENTRY_SIGNALS = {"ENTER_OPTIONS"}
EXIT_SIGNALS = {"EXIT_OPTIONS"}
DEFAULT_IV_SCORE_THRESHOLD = "60"
DEFAULT_TQS_THRESHOLD = "60"

# The refusing gate for each option-context status, in the order the backend
# applies them, so the ledger can say where a bar stopped.
GATE_LABELS = {
    "ENTRY_WINDOW_CLOSED": "Entry window",
    "ENTRY_CUTOFF": "Entry cutoff",
    "NO_EXPIRY": "DTE window",
    "MISSING_BOUNDARY": "RPS inputs",
    "ENTRY_GATE_CLOSED": "RPS floor",
    "NO_LIQUID_STRUCTURE": "Liquidity",
    "UNSUPPORTED_PROVIDER": "Chain provider",
    "NO_ELIGIBLE_STRUCTURE": "IV / POP / EV / TQS",
    "NO_IBKR_STRUCTURE": "Broker contracts",
    "EXPIRY_ALREADY_ENTERED": "One entry per expiry",
    "REENTRY_WAIT": "Wait after exit",
    "DAILY_ENTRY_CAP": "Entries per day",
    "NO_ENTRY_AFTER_LOSS": "Stop after a loss",
    "ENTRY_COST_TOO_HIGH": "Cost vs credit",
    "TQS_BELOW_MIN": "TQS floor",
    "ENTRY_PERSIST": "Bars in a row",
}


def _decimal(value):
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _text(value, places=2):
    number = _decimal(value)
    if number is None:
        return None
    return str(number.quantize(Decimal(1).scaleb(-places)))


def _money(value):
    return format(Decimal(value).quantize(Decimal("0.00000001")), "f")


def _passed(value, threshold):
    value, threshold = _decimal(value), _decimal(threshold)
    if value is None or threshold is None:
        return None
    return value >= threshold


def _label(key):
    return str(key or "").replace("_", " ").strip()


def _when(value):
    if value is None:
        return None
    parsed = value if hasattr(value, "isoformat") else parse_datetime(str(value))
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, datetime_timezone.utc)
    return parsed


def _iv_score(signal):
    signal = signal or {}
    return signal.get("iv_score", signal.get("score"))


def _candidate(row):
    signal = row.get("entry_signal") or {}
    return {
        "strategy_key": row.get("strategy_key"),
        "eligible": bool(row.get("eligible")),
        "rejection_reason": row.get("rejection_reason"),
        "iv_score": _iv_score(signal),
        "tqs": row.get("tqs"),
        "pop": row.get("pop"),
        "expected_pnl": row.get("expected_pnl"),
        "max_loss": row.get("max_loss"),
    }


def _best(rankings, selected_key=None):
    """The candidate a row is described by: the selected structure when one was
    entered, otherwise the best-ranked one (rankings arrive best first)."""
    if selected_key:
        for row in rankings:
            if row.get("strategy_key") == selected_key:
                return row
    return rankings[0] if rankings else None


def _max_tqs(rankings):
    values = [_decimal(row.get("tqs")) for row in rankings]
    values = [value for value in values if value is not None]
    return str(max(values)) if values else None


def _shared_rejections(rankings):
    """Refusal reasons every candidate shares -- the real holdup -- or else each
    candidate's own reason."""
    reasons = []
    for row in rankings:
        reason = row.get("rejection_reason")
        if reason:
            reasons.append(f"{_label(row.get('strategy_key'))}: {reason}")
    return reasons


def _thresholds(parameters):
    return {
        "rps_threshold": str(parameters.get("rps_threshold")) if parameters.get("rps_threshold") is not None else None,
        "iv_score_threshold": str(parameters.get("rps_iv_score_threshold", DEFAULT_IV_SCORE_THRESHOLD)),
        "tqs_threshold": str(parameters.get("rps_tqs_threshold", DEFAULT_TQS_THRESHOLD)),
    }


def _entry_reason(row):
    parts = [f"Entered {_label(row['selected_strategy']) or 'option structure'}"]
    checks = (
        ("RPS", row["rps"], row["rps_threshold"]),
        ("IV score", row["iv_score"], row["iv_score_threshold"]),
        ("TQS", row["tqs"], row["tqs_threshold"]),
    )
    for name, value, threshold in checks:
        if value is None:
            continue
        comparison = "≥" if _passed(value, threshold) else "vs"
        parts.append(f"{name} {_text(value)} {comparison} {_text(threshold) or '—'}")
    return "; ".join(parts)


def _decision(signal_type, next_state, has_targets):
    if signal_type in ENTRY_SIGNALS:
        return "ENTERED"
    if signal_type in EXIT_SIGNALS:
        return "EXITED"
    if signal_type == "HOLD_OPTIONS":
        return "HOLDING"
    if signal_type == "HOLD" and next_state in {"ENTRY_PENDING", "EXIT_PENDING"}:
        return "ORDERS_WORKING"
    if signal_type == "NO_ACTION":
        return "NO_TRADE"
    return "TARGET_SET" if has_targets else "NO_TRADE"


def _snapshot_evidence(snapshot):
    source = snapshot.source_snapshot or {}
    return {
        "rps_observation": source.get("rps_observation") or {},
        "selection_evidence": source.get("selection_evidence") or {},
        "entry_threshold": source.get("entry_threshold"),
    }


GATE_HOLD_KEYS = ("capture", "peak_capture", "pnl_points_mid", "locked_profit_after_close_rs", "cost_to_close_mid",
                  "cost_to_close_exec", "locked_profit_exec_rs", "entry_credit", "max_loss", "trading_days_to_expiry",
                  # Band-break exit and marks check (phases 4 and 6); null unless the strategy has the switch on.
                  "lower_trigger", "upper_trigger", "band_check_ran", "bar_close", "marks_valid")
SOFT_HOLD_KEYS = ("current_pnl", "peak_pnl", "max_profit", "profit_capture_pct", "profit_giveback_pct",
                  "iv_change_pct", "volume_change_pct", "probability_of_profit", "probability_of_loss",
                  "expected_pnl_if_hold", "current_iv", "dte")


def _hold_view(option):
    """The open trade on this bar: the exit check's own numbers (measured, never filled in) plus the live RPS / IV.

    Entry scores (RPS, IV score, TQS) stay what they were at entry -- the record of why the trade was taken; this is
    the position-monitoring side. When the check could not run, ``unavailable`` says why and no number is shown.
    """
    gate, soft = option.get("exit_gate") or {}, option.get("exit_decision") or {}
    live = option.get("live_view") or {}
    if gate:
        metrics = gate.get("metrics") or {}
        view = {"source": "EXIT_GATE", "action": gate.get("action"), "reason": gate.get("reason"),
                "detail": gate.get("detail"), "profile": gate.get("profile"),
                "stop_cost_to_close": gate.get("stop_cost_to_close"), "quote_error": gate.get("quote_error"),
                **{key: metrics.get(key) for key in GATE_HOLD_KEYS}}
        if not metrics:
            view["unavailable"] = gate.get("detail") or gate.get("quote_error") or "the exit gate had no fresh quotes"
    elif soft:
        metrics = soft.get("metrics") or {}
        view = {"source": "SOFT_EXIT", "action": soft.get("decision"), "reason_codes": soft.get("reason_codes"),
                **{key: metrics.get(key) for key in SOFT_HOLD_KEYS}}
    elif option.get("status") == "LOCKED_POSITION":
        view = {"source": None, "unavailable": option.get("reason") or "the hold check could not run"}
    else:
        return None
    view["live"] = {key: live.get(key) for key in (
        "rps", "rps_note", "rps_unavailable", "atr_support", "atr_resistance",
        "short_iv_now", "short_iv_entry", "iv_unavailable")} if live else None
    return view


def _selector_view(selection):
    """The two-sided selector's own measures (it has no IV score or TQS), when the row came from it."""
    if not str(selection.get("model") or "").startswith("finflock-structure-selector"):
        return None
    inputs = selection.get("inputs") or {}
    iv, rv = _float(inputs.get("iv_atm")), _float(inputs.get("realised_vol_10d"))
    return {
        "structure": selection.get("structure"), "expiry": selection.get("expiry"),
        "trading_days_to_expiry": selection.get("trading_days_to_expiry"),
        "iv_atm": iv, "realised_vol_10d": rv, "iv_rv": round(iv / rv, 4) if iv and rv else None,
        "breach_put": selection.get("breach_prob_put"), "breach_call": selection.get("breach_prob_call"),
        "est_credit": selection.get("est_credit"), "max_loss": selection.get("max_loss"),
        "reason": selection.get("reason"),
    }


def _float(value):
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _pct(value, digits=0):
    number = _float(value)
    return "—" if number is None else f"{number * 100:.{digits}f}%"


def _hold_line(hold):
    """One sentence for the 'Why' column of a holding row."""
    if hold.get("unavailable"):
        return f"Live hold values unavailable: {hold['unavailable']}"
    if hold.get("source") == "EXIT_GATE":
        parts = [f"captured {_pct(hold.get('capture'))} (peak {_pct(hold.get('peak_capture'))})"]
        if hold.get("cost_to_close_mid") is not None:
            stop = hold.get("stop_cost_to_close")
            parts.append(f"close cost {_text(hold['cost_to_close_mid'])}" + (f" · stop at {_text(stop)}" if stop else ""))
        if hold.get("locked_profit_after_close_rs") is not None:
            parts.append(f"₹{_text(hold['locked_profit_after_close_rs'])} if closed now")
        if hold.get("locked_profit_exec_rs") is not None:
            parts.append(f"₹{_text(hold['locked_profit_exec_rs'])} if closed at bid/ask, after charges")
        if hold.get("trading_days_to_expiry") is not None:
            parts.append(f"{_text(hold['trading_days_to_expiry'], 2)} trading days left")
        return f"Exit check {hold.get('action') or ''}: " + " · ".join(parts)
    parts = [f"P&L {_text(hold.get('current_pnl'))}", f"captured {_pct(hold.get('profit_capture_pct'))}",
             f"giveback {_pct(hold.get('profit_giveback_pct'))}", f"IV {_pct(hold.get('iv_change_pct'))}",
             f"POP {_pct(hold.get('probability_of_profit'))}"]
    if hold.get("dte") is not None:
        parts.append(f"{hold['dte']} DTE")
    return "Soft-exit check: " + " · ".join(parts)


def _band_ids(run):
    """Every band id a run's stored context names: today's band, the entry band, the observation's."""
    context = run.context_snapshot or {}
    option = (context.get("bar") or {}).get("option_context") or {}
    gate, live = option.get("exit_gate") or {}, option.get("live_view") or {}
    return {value for value in (
        option.get("band_id"), (option.get("rps_observation") or {}).get("band_id"), gate.get("band_id"),
        gate.get("entry_band_id"), live.get("band_id"), live.get("entry_band_id"),
        (context.get("strategy_state_data") or {}).get("entry_band_id"),
    ) if value}


def _band_view(row, bands, band_id, entry_band_id):
    """Put the stored band on a ledger row: today's numbers, where the spot sits in it, and the entry band beside it.

    A row without a band id (older rows, or a bar that never reached the observation) keeps the numbers it already had.
    """
    row.update({"band_id": None, "band_stale": None, "prior_close_source": None, "position_in_band": None,
                "to_support": None, "to_resistance": None, "entry_band": None})
    band = bands.get(band_id) if band_id else None
    if band is not None:
        row["band_id"], row["band_stale"], row["prior_close_source"] = band.band_id, band.stale, band.prior_close_source
        row["atr_support"], row["atr_resistance"] = round(band.support, 6), round(band.resistance, 6)
        spot, width = _float(row.get("spot")), band.resistance - band.support
        if spot is not None and width > 0:
            row["position_in_band"] = round((spot - band.support) / width, 4)
            row["to_support"], row["to_resistance"] = round(spot - band.support, 2), round(band.resistance - spot, 2)
    entry = bands.get(entry_band_id) if entry_band_id else None
    if entry is not None:
        row["entry_band"] = {"band_id": entry.band_id, "support": round(entry.support, 6),
                             "resistance": round(entry.resistance, 6)}


def _run_row(run, parameters, snapshots, bands=None):
    context = run.context_snapshot or {}
    bar = context.get("bar") or {}
    option = bar.get("option_context") or {}
    signal = getattr(run, "signal", None)
    signal_type = signal.signal_type if signal else None
    prior_state = context.get("strategy_state_data") or {}
    targets = list(run.targets.all())
    snapshot = snapshots.get(option.get("selection_snapshot_id"))
    if snapshot is None and option.get("status") in {"HOLDING", "SOFT_EXIT", "LOCKED_POSITION", "EXIT_GATE_EXIT"}:
        snapshot = snapshots.get(prior_state.get("selection_snapshot_id"))
    evidence = _snapshot_evidence(snapshot) if snapshot else {}
    measured = option.get("rps_observation") or {}
    observation = measured or evidence.get("rps_observation") or {}
    selection = option.get("selection_evidence") or evidence.get("selection_evidence") or {}
    rankings = list(selection.get("rankings") or option.get("candidate_rankings") or [])
    selected_key = option.get("selected_strategy") or (snapshot.selected_strategy if snapshot else None)
    best = _best(rankings, selected_key if signal_type in ENTRY_SIGNALS else None)
    best_signal = (best or {}).get("entry_signal") or selection.get("entry_signal") or {}
    thresholds = _thresholds(parameters)
    if option.get("entry_threshold") is not None:
        thresholds["rps_threshold"] = str(option["entry_threshold"])
    elif evidence.get("entry_threshold") is not None:
        thresholds["rps_threshold"] = str(evidence["entry_threshold"])

    status = option.get("status")
    if signal_type == "NO_ACTION" and signal and "already entered this contract expiry" in (signal.reason or ""):
        status = "EXPIRY_ALREADY_ENTERED"
    decision = "ERROR" if run.status == "ERROR" else _decision(signal_type, None, bool(targets))
    if signal_type == "HOLD" and signal and "still active" in (signal.reason or ""):
        decision = "ORDERS_WORKING"

    rps = option.get("entry_score")
    if rps is None and snapshot is not None:
        rps = str(snapshot.entry_score)
    row = {
        "id": f"run:{run.pk}",
        "run_id": run.pk,
        "time": _when(bar.get("window_end")) or (signal.signal_time if signal else run.started_at),
        "evaluated_at": run.completed_at or run.started_at,
        "bar_close": bar.get("close"),
        # A bar measured on its own observation reports that spot; any other
        # bar (a hold, an exit) reports its own close, never the entry spot.
        "spot": measured.get("spot") if measured.get("spot") is not None else (
            bar.get("close") if bar.get("close") is not None and signal_type not in ENTRY_SIGNALS
            else (str(snapshot.spot) if snapshot else None)
        ),
        "decision": decision,
        "signal_type": signal_type,
        "status": status or (run.status if run.status == "ERROR" else signal_type),
        "gate": GATE_LABELS.get(status),
        "rps": rps,
        "iv_score": _iv_score(best_signal),
        "iv_rank": best_signal.get("iv_rank"),
        "iv_percentile": best_signal.get("iv_percentile"),
        "tqs": (best or {}).get("tqs") if signal_type in ENTRY_SIGNALS else _max_tqs(rankings),
        **thresholds,
        "atr_support": observation.get("atr_support") if observation.get("atr_support") is not None else (str(snapshot.atr_support) if snapshot else None),
        "atr_resistance": observation.get("atr_resistance") if observation.get("atr_resistance") is not None else (str(snapshot.atr_resistance) if snapshot else None),
        "oi_support": observation.get("oi_support"),
        "oi_resistance": observation.get("oi_resistance"),
        "selected_strategy": selected_key if signal_type in ENTRY_SIGNALS | EXIT_SIGNALS | {"HOLD_OPTIONS", "HOLD"} else None,
        "candidates": [_candidate(item) for item in rankings],
        "orders": [],
        "target_count": len(targets),
        # RPS / IV score / TQS on a holding or exit row are the entry values the structure is locked to.
        "values_basis": "ENTRY" if decision in {"HOLDING", "EXITED"} and snapshot is not None else "BAR",
        "hold": _hold_view(option) if decision in {"HOLDING", "EXITED"} else None,
        "exit_audit": None,   # filled in once the orders are attached (`_exit_audit`)
        "exit_reason_codes": None,   # set below on an exit row
        "selector": _selector_view(selection),
    }
    row["rps_passed"] = _passed(row["rps"], row["rps_threshold"])
    row["iv_passed"] = _passed(row["iv_score"], row["iv_score_threshold"])
    row["tqs_passed"] = _passed(row["tqs"], row["tqs_threshold"])
    managing = option.get("status") in HOLD_STATUSES
    gate, live = option.get("exit_gate") or {}, option.get("live_view") or {}
    # A bar managing an open trade reports today's band (and the entry band beside it); any other bar reports the band
    # it was measured against. A row that names no band keeps the entry values it always had.
    today = option.get("band_id") or measured.get("band_id") or live.get("band_id") or gate.get("band_id")
    if today is None and snapshot is not None and not managing:
        today = snapshot.band_id
    entry = (option.get("entry_band_id") or gate.get("entry_band_id") or live.get("entry_band_id")
             or prior_state.get("entry_band_id") or (snapshot.band_id if snapshot else None)) if managing else None
    _band_view(row, bands or {}, today, entry)

    if run.status == "ERROR":
        reason, details = run.error or "Strategy evaluation failed", []
    elif decision == "ENTERED":
        reason = _entry_reason(row)
        details = [option.get("reason")] if option.get("reason") else []
        if best and best.get("pop") is not None:
            details.append(f"POP {_text(best.get('pop'), 4)} · expected P&L {_text(best.get('expected_pnl')) or '—'}")
    elif decision == "EXITED":
        reason = (signal.reason if signal else "") or "Exit"
        row["exit_reason_codes"] = _exit_codes(row["hold"], reason)
        details = [option.get("reason")] if option.get("reason") and option.get("reason") != reason else []
        if row["hold"] and not row["hold"].get("unavailable"):
            details.append("At exit: " + _hold_line(row["hold"]))
    elif decision == "HOLDING":
        reason = f"Holding {_label(selected_key) or 'position'}: {option.get('reason') or (signal.reason if signal else '')}".rstrip(": ")
        details = []
        if row["hold"]:
            details.append(_hold_line(row["hold"]))
            live = row["hold"].get("live") or {}
            now = []
            if live.get("rps") is not None:
                now.append(f"RPS now {_text(live['rps'], 2)} (entry {_text(row['rps'], 2) or '—'})")
            if live.get("short_iv_now") is not None:
                now.append(f"short-leg IV {_pct(live['short_iv_now'], 1)} (entry {_pct(live.get('short_iv_entry'), 1)})")
            if now:
                details.append(" · ".join(now))
        if snapshot:
            details.append("RPS, IV score, TQS and the ATR band in the columns are the entry values (locked)")
    else:
        reason = option.get("reason") or (signal.reason if signal else "") or "No action"
        if status == "EXPIRY_ALREADY_ENTERED" and signal:
            reason = signal.reason
        if status == "ENTRY_WINDOW_CLOSED":
            opens = parameters.get("rps_market_open_time")
            delay = parameters.get("rps_entry_delay_minutes")
            if opens is not None:
                reason = f"{reason} (opens {opens}{f' + {delay} min' if delay else ''})"
        details = _shared_rejections(rankings) if status in {"NO_ELIGIBLE_STRUCTURE", "NO_IBKR_STRUCTURE"} else []
        if selection.get("reason") and selection.get("reason") != reason:
            details.insert(0, selection["reason"])
    row["reason"] = reason
    row["reason_details"] = [item for item in details if item]
    return row


# The plugin's own texts for the two exits that carry no reason code (expiry and the hold period).
_EXIT_TEXT_CODES = {"Contract expiry exit": "EXPIRY_EXIT", "Strategy hold-period exit": "HOLD_PERIOD_EXIT"}


def _exit_codes(hold, reason):
    """The reason codes of an exit decision, as recorded: the gate's reason when it said EXIT, the soft exit's codes, or
    the expiry / hold-period exit by their fixed text. A later 'exit in progress' row has none of its own (empty list)."""
    if hold and hold.get("source") == "EXIT_GATE":
        return [hold["reason"]] if hold.get("action") == "EXIT" and hold.get("reason") else []
    if hold and hold.get("source") == "SOFT_EXIT":
        return [str(code) for code in hold.get("reason_codes") or []]
    code = _EXIT_TEXT_CODES.get(str(reason or ""))
    return [code] if code else []


def _exit_audit(row):
    """Mark against fill for an exit (ATR band plan, phase 7). Reporting only, from what is recorded.

    `mark_loss` is what the exit gate saw (cost to close at mid less the credit); `fill_loss` is what the exit fills
    cost (their net debit less the credit); `fill_vs_mark` is the difference per point (negative: the fills were
    better than the mark). `booked_rs` is the exit's result in rupees after the exit's own charges (entry charges are not
    in it). When a figure is not recorded the answer says which, and nothing is estimated.
    """
    if row.get("decision") != "EXITED":
        return None
    hold = row.get("hold")
    if not hold:
        return {"unavailable": "no exit check was recorded on this row"}
    if hold.get("unavailable"):
        return {"unavailable": f"exit check unavailable: {hold['unavailable']}"}
    mid, credit = _float(hold.get("cost_to_close_mid")), _float(hold.get("entry_credit"))
    if mid is None or credit is None:
        return {"unavailable": "no cost to close at mid (or entry credit) was recorded at this exit"}
    orders = row.get("orders") or []
    if not orders:
        return {"unavailable": "no exit orders attached to this row"}
    if any(order.get("status") != "FILLED" for order in orders):
        return {"unavailable": "an exit order is not filled yet"}
    sides = [order.get("side") for order in orders]
    if sides.count("BUY") != sides.count("SELL"):
        return {"unavailable": f"exit legs do not pair up ({sides.count('BUY')} buys, {sides.count('SELL')} sells): "
                               "not every leg's order is attached"}
    if len({order.get("symbol") for order in orders}) != len(orders):
        return {"unavailable": "a leg has more than one exit order"}
    quantities = {_float(order.get("attributed_quantity")) for order in orders}
    if len(quantities) != 1 or None in quantities or not next(iter(quantities)):
        return {"unavailable": "attributed quantities differ between the exit legs"}
    units = int(next(iter(quantities)))
    debit = sum((1 if order["side"] == "BUY" else -1) * Decimal(str(order["average_fill_price"])) for order in orders)
    fees = sum((Decimal(str(order.get("commission") or 0)) for order in orders), Decimal(0))
    audit = band_engine.exit_audit(mid, float(debit), credit, units, float(fees))
    return {**audit, "units": units, "fees_rs": round(float(fees), 2), "fill_debit": round(float(debit), 2),
            "cost_to_close_mid": mid, "entry_credit": credit}


def _exit_audit_line(audit):
    return (f"Exit fills: debit {audit['fill_debit']:.2f} against {audit['cost_to_close_mid']:.2f} at mid "
            f"({audit['fill_vs_mark']:+.2f}); loss {audit['fill_loss']:.2f} points on the fills, "
            f"{audit['mark_loss']:.2f} on the mark; booked ₹{audit['booked_rs']:.2f} after ₹{audit['fees_rs']:.2f} charges")


def _job_row(job):
    details = job.error_details or {}
    waiting_quotes = job.status == "WAITING_FOR_INPUT" and details.get("input_kind") == "OPTION_QUOTES"
    message = details.get("message") or job.error_code or job.status.replace("_", " ").lower()
    return {
        "id": f"job:{job.pk}",
        "run_id": None,
        "time": job.event_time,
        "evaluated_at": job.updated_at,
        "bar_close": None,
        "spot": None,
        "decision": "AWAITING_QUOTES" if waiting_quotes else "NOT_EVALUATED",
        "signal_type": None,
        "status": job.error_code or job.status,
        "gate": "Option quotes" if waiting_quotes else None,
        "rps": None, "iv_score": None, "iv_rank": None, "iv_percentile": None, "tqs": None,
        "rps_threshold": None, "iv_score_threshold": None, "tqs_threshold": None,
        "rps_passed": None, "iv_passed": None, "tqs_passed": None,
        "atr_support": None, "atr_resistance": None, "oi_support": None, "oi_resistance": None,
        "band_id": None, "band_stale": None, "prior_close_source": None, "position_in_band": None,
        "to_support": None, "to_resistance": None,
        "entry_band": None,
        "exit_audit": None,
        "exit_reason_codes": None,
        "selected_strategy": None,
        "candidates": [],
        "orders": [],
        "target_count": 0,
        "reason": (
            f"Entry selected; waiting for executable broker quotes on every leg ({message})"
            if waiting_quotes else f"Bar not evaluated: {message}"
        ),
        "reason_details": [f"Attempt {job.attempt_count}", f"Job status {job.status}"],
    }


def _attributed_fill(attribution, intent, order):
    """(quantity, commission) of the order's fills that belong to this strategy, split as `apply_execution` splits."""
    from apps.oms.services import attribution_base_quantity

    shares = intent.attributions.all()
    gross = sum((abs(Decimal(item.allocated_quantity)) for item in shares), Decimal(0)) or Decimal(1)
    share = abs(Decimal(attribution.allocated_quantity)) / gross
    base = attribution_base_quantity(shares, order)
    fills = list(order.fills.all())
    quantity = sum((abs(Decimal(attribution.allocated_quantity)) * Decimal(fill.quantity) / base for fill in fills),
                   Decimal(0)) if base else Decimal(0)
    return quantity, sum((Decimal(fill.commission) * share for fill in fills), Decimal(0))


def _attach_orders(rows, instance):
    """Attach the orders a trade decision produced: every strategy order created
    after that decision and before the next one."""
    from apps.allocation.models import OrderIntentAttribution

    trades = sorted((row for row in rows if row["decision"] in {"ENTERED", "EXITED", "TARGET_SET"}),
                    key=lambda row: row["evaluated_at"] or row["time"])
    if not trades:
        return
    attributions = list(OrderIntentAttribution.objects.filter(strategy_instance=instance)
        .select_related("order_intent__order", "order_intent__instrument")
        .prefetch_related("order_intent__order__fills", "order_intent__attributions")
        .order_by("order_intent__created_at"))
    for index, row in enumerate(trades):
        start = row["evaluated_at"] or row["time"]
        end = trades[index + 1]["evaluated_at"] if index + 1 < len(trades) else None
        for attribution in attributions:
            intent = attribution.order_intent
            order = getattr(intent, "order", None)
            if order is None or intent.created_at < start or (end and intent.created_at >= end):
                continue
            attributed, commission = _attributed_fill(attribution, intent, order)
            row["orders"].append({
                "id": order.internal_id, "symbol": intent.instrument.symbol, "side": intent.side,
                "quantity": str(order.quantity), "filled_quantity": str(order.filled_quantity),
                "average_fill_price": str(order.average_fill_price), "status": order.status,
                # This strategy's share of what filled, and of the charges (as `attributed_fills` splits them).
                "attributed_quantity": str(attributed), "commission": str(commission),
            })
    # An entry that sent nothing before the strategy had to select again (it was queued behind another strategy's
    # orders) is not a second trade.
    for row, following in zip(trades, trades[1:]):
        if row["decision"] == following["decision"] == "ENTERED" and not row["orders"]:
            row["decision"] = "ORDERS_WORKING"
            row["reason"] = "Entry was waiting for its turn and no order was sent; selected again on the next bar"


def strategy_ledger(instance, limit=LEDGER_LIMIT):
    """One row per evaluated bar, newest first, saying what was decided and why."""
    runs = list(instance.runs.select_related("signal").prefetch_related("targets")
        .order_by("-started_at", "-pk")[:limit])
    snapshot_ids = set()
    for run in runs:
        option = ((run.context_snapshot or {}).get("bar") or {}).get("option_context") or {}
        prior = (run.context_snapshot or {}).get("strategy_state_data") or {}
        for value in (option.get("selection_snapshot_id"), prior.get("selection_snapshot_id")):
            if value:
                snapshot_ids.add(int(value))
    snapshots = {item.pk: item for item in OptionSelectionSnapshot.objects.filter(pk__in=snapshot_ids)}
    parameters = instance.parameters or {}
    # One query for every band the page names (none when no row names one).
    band_ids = {value for run in runs for value in _band_ids(run)} | {
        item.band_id for item in snapshots.values() if item.band_id}
    bands = {item.band_id: item for item in SessionBand.objects.filter(
        instrument=instance.instrument, k=band_k(parameters), band_id__in=band_ids,
    )} if band_ids else {}
    rows = [_run_row(run, parameters, snapshots, bands) for run in runs]
    oldest = rows[-1]["time"] if len(rows) >= limit else None
    jobs = instance.evaluation_jobs.filter(
        strategy_run__isnull=True, status__in=["WAITING_FOR_INPUT", "RETRY", "FAILED"],
    ).order_by("-event_time")[:limit]
    rows.extend(_job_row(job) for job in jobs if oldest is None or job.event_time >= oldest)
    _attach_orders(rows, instance)
    for row in rows:
        audit = row["exit_audit"] = _exit_audit(row)
        if audit and not audit.get("unavailable"):
            row["reason_details"] = [*row["reason_details"], _exit_audit_line(audit)]
    rows.sort(key=lambda row: (row["time"] or timezone.now(), row["id"]), reverse=True)
    return rows[:limit]


def atr_bands(ledger, bars, instance=None):
    """The ATR band for every chart bar.

    With `instance`, each bar takes the stored band that was current at its `window_end`: the latest one computed at or
    before the bar, so a band rebuilt during the session shows as a step. A bar before the session's first band takes
    that first band. Dates with no stored band (sessions from before bands were stored) keep the old rule: the band
    of the first ledger row of the date.
    """
    stored = {}
    if instance is not None and bars:
        days = {bar.window_end.date() for bar in bars}
        for band in SessionBand.objects.filter(
            instrument=instance.instrument, k=band_k(instance.parameters), session_date__in=days,
        ).order_by("computed_at", "pk"):
            stored.setdefault(band.session_date, []).append(band)
    by_date = {}
    for row in sorted(ledger, key=lambda item: item["time"]):
        support, resistance = _decimal(row["atr_support"]), _decimal(row["atr_resistance"])
        if support is None or resistance is None or row["time"] is None:
            continue
        by_date.setdefault(row["time"].date(), (support, resistance))
    points = []
    for bar in bars:
        day = bar.window_end.date()
        if day in stored:
            current = [band for band in stored[day] if band.computed_at <= bar.window_end]
            band = current[-1] if current else stored[day][0]
            points.append({"time": bar.window_end, "support": str(_decimal(band.support)),
                           "resistance": str(_decimal(band.resistance)), "band_id": band.band_id, "stale": band.stale})
        elif day in by_date:
            points.append({"time": bar.window_end, "support": str(by_date[day][0]), "resistance": str(by_date[day][1])})
    return points


def attributed_fills(instance):
    """This strategy's share of every fill, exactly as `apply_execution`
    attributes it to `StrategyAttributedPosition`."""
    from apps.allocation.models import OrderIntentAttribution
    from apps.oms.services import attribution_base_quantity

    attributions = list(OrderIntentAttribution.objects.filter(strategy_instance=instance)
        .select_related("order_intent__order", "order_intent__instrument")
        .prefetch_related("order_intent__order__fills", "order_intent__attributions"))
    events = []
    for attribution in attributions:
        intent = attribution.order_intent
        order = getattr(intent, "order", None)
        if order is None or not order.quantity:
            continue
        gross = sum((abs(Decimal(item.allocated_quantity)) for item in intent.attributions.all()), Decimal(0)) or Decimal(1)
        share = abs(Decimal(attribution.allocated_quantity)) / gross
        multiplier = Decimal(intent.instrument.multiplier or 1)
        base = attribution_base_quantity(intent.attributions.all(), order)
        for fill in order.fills.all():
            quantity = Decimal(attribution.allocated_quantity) * Decimal(fill.quantity) / base
            if not quantity:
                continue
            events.append({
                "time": fill.executed_at, "execution_id": fill.execution_id,
                "instrument_id": intent.instrument_id, "symbol": intent.instrument.symbol,
                "quantity": quantity, "price": Decimal(fill.price), "multiplier": multiplier,
                "commission": Decimal(fill.commission) * share, "currency": fill.currency,
                "order_id": order.internal_id, "side": intent.side,
                # One rebalance run is one entry or one exit decision, however many stages and orders it takes.
                "rebalance_id": intent.rebalance_id, "asset_class": intent.instrument.asset_class,
            })
    # Exact offsets between strategies settle internally with no broker order (rebalancing.services).
    from apps.allocation.models import StrategyInternalCross
    for cross in StrategyInternalCross.objects.filter(strategy_instance=instance).select_related("instrument"):
        quantity = Decimal(cross.quantity)
        events.append({
            "time": cross.created_at, "execution_id": f"internal-cross:{cross.pk}",
            "instrument_id": cross.instrument_id, "symbol": cross.instrument.symbol,
            "quantity": quantity, "price": Decimal(cross.price),
            "multiplier": Decimal(cross.instrument.multiplier or 1), "commission": Decimal(0),
            "currency": cross.currency or cross.instrument.currency, "order_id": "",
            "side": "BUY" if quantity > 0 else "SELL", "internal_cross": True,
        })
    # Positions closed without an order of the strategy's own: expiry settlement, or voided after the broker
    # account was reset (errorfixx.md F9, F8).
    from apps.allocation.models import StrategySettlement
    for settlement in StrategySettlement.objects.filter(strategy_instance=instance).select_related("instrument"):
        quantity = Decimal(settlement.quantity)
        events.append({
            "time": settlement.settled_at, "execution_id": f"settlement:{settlement.pk}",
            "instrument_id": settlement.instrument_id, "symbol": settlement.instrument.symbol,
            "quantity": quantity, "price": Decimal(settlement.price),
            "multiplier": Decimal(settlement.instrument.multiplier or 1), "commission": Decimal(0),
            "currency": settlement.currency or settlement.instrument.currency, "order_id": "",
            "side": "BUY" if quantity > 0 else "SELL", "settlement": settlement.reason,
        })
    events.sort(key=lambda item: (item["time"], item["execution_id"]))
    return events


def _apply(book, event):
    """Weighted-average accounting, identical to the portfolio ledger."""
    quantity, average = book["quantity"], book["average"]
    signed = event["quantity"]
    updated = quantity + signed
    realized = Decimal(0)
    if quantity == 0 or quantity * signed > 0:
        if updated:
            book["average"] = (abs(quantity) * average + abs(signed) * event["price"]) / abs(updated)
    else:
        closed = min(abs(quantity), abs(signed))
        direction = Decimal(1) if quantity > 0 else Decimal(-1)
        realized = (event["price"] - average) * closed * direction * event["multiplier"]
        if updated == 0:
            book["average"] = Decimal(0)
        elif quantity * updated < 0:
            book["average"] = event["price"]
    book["quantity"] = updated
    book["last_price"] = event["price"]
    book["multiplier"] = event["multiplier"]
    return realized


def _unrealized(books, marks=None):
    total = Decimal(0)
    for instrument_id, book in books.items():
        if not book["quantity"]:
            continue
        mark = (marks or {}).get(instrument_id, book["last_price"])
        total += (mark - book["average"]) * book["quantity"] * book["multiplier"]
    return total


def _marks(instrument_ids, portfolio):
    from apps.market_streams.models import InstrumentMarketState
    from apps.portfolios.models import PortfolioPosition

    marks = {}
    for state in InstrumentMarketState.objects.filter(instrument_id__in=instrument_ids, reference_price__isnull=False):
        marks[state.instrument_id] = {
            "price": Decimal(state.reference_price), "source": state.reference_price_source or "MARKET_STATE",
            "fresh": state.is_usable(), "as_of": state.latest_event_at,
        }
    for position in PortfolioPosition.objects.filter(portfolio=portfolio, instrument_id__in=instrument_ids):
        if position.instrument_id not in marks and Decimal(position.market_price):
            marks[position.instrument_id] = {
                "price": Decimal(position.market_price), "source": "PORTFOLIO_POSITION",
                "fresh": False, "as_of": position.updated_at,
            }
    return marks


def trade_points(events):
    """Entry and exit points: the strategy's gross exposure leaving and
    returning to flat. A multi-leg structure is one entry, not one per leg."""
    points = []
    positions = defaultdict(Decimal)
    current = None
    for event in events:
        was_flat = not any(positions.values())
        positions[event["instrument_id"]] += event["quantity"]
        is_flat = not any(positions.values())
        if was_flat and not is_flat:
            current = {"time": event["time"], "type": "ENTRY", "fills": 0, "legs": set(), "status": "FILLED"}
            points.append(current)
        elif not was_flat and is_flat:
            current = {"time": event["time"], "type": "EXIT", "fills": 0, "legs": set(), "status": "FILLED"}
            points.append(current)
        if current is not None:
            current["fills"] += 1
            current["legs"].add(event["symbol"])
            current["last_time"] = event["time"]
    return points


def _marks_valid(instance, books, unrealized):
    """Whether the open structure's unrealised P&L is possible: between minus its maximum loss (less the fees paid to open
    it, and a rupee) and plus its full credit. True when nothing is open. None when the open legs are not the credit
    structure the strategy recorded (half built or half closed, a stock, or no record), so there is nothing to compare."""
    from datetime import date, datetime, time

    from .option_analytics import gate_runtime

    open_books = {instrument_id: book for instrument_id, book in books.items() if book["quantity"]}
    if not open_books:
        return True
    state = instance.state_data or {}
    legs = list(state.get("legs") or [])
    if not legs or not state.get("expiration") or set(open_books) != {int(leg["instrument_id"]) for leg in legs}:
        return None
    try:
        expiry = date.fromisoformat(str(state["expiration"])[:10])
        position = gate_runtime.build_position(
            state_legs=legs,
            held={instrument_id: (float(book["quantity"]), float(book["average"])) for instrument_id, book in open_books.items()},
            expiry=expiry, opened_at=datetime.combine(expiry, time.min), structure_key=state.get("selected_strategy"),
            position_id=instance.pk,
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    if position is None:
        return None
    fees = sum((book["open_commission"] for book in open_books.values()), Decimal(0))
    lower = -Decimal(str(position.max_loss)) * position.units - fees - 1
    upper = Decimal(str(position.entry_credit)) * position.units + 1
    return bool(lower <= unrealized <= upper)


def strategy_pnl(instance, complete_structures_only=True):
    """Running P&L of this strategy alone: realized plus open mark-to-market on
    the quantity attributed to it, net of its share of commissions.

    The series has one point per fill, except that the fills of one rebalance run on option contracts (one entry or one
    exit of a structure, staged: hedges first, shorts later; on an exit, shorts first) give one point, after the run's last
    fill. A point between the first and last fill marks the legs not yet traded at their last fill price, which can be a
    day old, and drew a spike (15 and 17 Dec 2026). Every point kept is the point it was. `complete_structures_only=False`
    gives the old series, one point per fill. The totals and every other field are the same either way."""
    events = attributed_fills(instance)
    last_of_run = {}
    if complete_structures_only:
        for index, event in enumerate(events):
            if event.get("rebalance_id") and event.get("asset_class") == "OPT":
                last_of_run[event["rebalance_id"]] = index
    books = defaultdict(lambda: {"quantity": Decimal(0), "average": Decimal(0), "last_price": Decimal(0),
                                 "multiplier": Decimal(1), "symbol": "", "realized": Decimal(0), "commission": Decimal(0),
                                 "open_commission": Decimal(0)})
    realized = commission = Decimal(0)
    series = []
    currency = instance.instrument.currency
    for index, event in enumerate(events):
        book = books[event["instrument_id"]]
        book["symbol"] = event["symbol"]
        gain = _apply(book, event)
        book["realized"] += gain
        book["commission"] += event["commission"]
        # Fees paid to open what is still open: they start again when the leg goes flat.
        book["open_commission"] = book["open_commission"] + event["commission"] if book["quantity"] else Decimal(0)
        realized += gain
        commission += event["commission"]
        currency = event["currency"] or currency
        if last_of_run.get(event.get("rebalance_id"), index) != index:
            continue    # inside an entry or exit that is still being filled
        unrealized = _unrealized(books)
        series.append({"time": event["time"], "realized": _money(realized - commission),
                       "unrealized": _money(unrealized), "total": _money(realized - commission + unrealized),
                       "mark_basis": "LAST_FILL"})
    marks = _marks(list(books), instance.portfolio)
    legs = []
    unrealized = Decimal(0)
    complete = True
    for instrument_id, book in books.items():
        mark = marks.get(instrument_id)
        if book["quantity"]:
            if mark is None:
                complete = False
            price = mark["price"] if mark else book["last_price"]
            leg_unrealized = (price - book["average"]) * book["quantity"] * book["multiplier"]
            unrealized += leg_unrealized
        else:
            price, leg_unrealized = (mark["price"] if mark else None), Decimal(0)
        legs.append({
            "instrument_id": instrument_id, "symbol": book["symbol"], "quantity": _money(book["quantity"]),
            "average_price": _money(book["average"]), "mark_price": None if price is None else _money(price),
            "mark_source": mark["source"] if mark else ("LAST_FILL" if book["quantity"] else None),
            "mark_fresh": bool(mark and mark["fresh"]), "multiplier": _money(book["multiplier"]),
            "realized_pnl": _money(book["realized"] - book["commission"]),
            "unrealized_pnl": _money(leg_unrealized), "open": bool(book["quantity"]),
        })
    now = timezone.now()
    total = realized - commission + unrealized
    if events:
        series.append({"time": now, "realized": _money(realized - commission), "unrealized": _money(unrealized),
                       "total": _money(total), "mark_basis": "CURRENT_MARK"})
    open_legs = [leg for leg in legs if leg["open"]]
    return {
        "currency": currency,
        "running_pnl": _money(total),
        "realized_pnl": _money(realized - commission),
        "gross_realized_pnl": _money(realized),
        "unrealized_pnl": _money(unrealized),
        "commissions": _money(commission),
        "open_position": bool(open_legs),
        "marks_complete": complete,
        "marks_fresh": all(leg["mark_fresh"] for leg in open_legs) if open_legs else True,
        "marks_valid": _marks_valid(instance, books, unrealized),
        "fill_count": len(events),
        "legs": sorted(legs, key=lambda leg: (not leg["open"], leg["symbol"])),
        "series": series,
        "as_of": now,
        "scope": "STRATEGY_ATTRIBUTED_FILLS",
    }


def _marker_row(ledger, kind, after, until):
    """The ledger row that decided a trade point, or None. Rows are compared by time; nothing is guessed.

    An entry is decided by the last ENTERED row before its first fill; an exit by the FIRST EXITED row after the entry's
    first fill (the rows that follow it, while the exit orders work, repeat the exit without its reason)."""
    decision = "ENTERED" if kind == "ENTRY" else "EXITED"
    rows = sorted((row for row in ledger if row["decision"] == decision and row["time"] <= until
                   and (after is None or row["time"] > after)), key=lambda row: row["time"])
    if not rows:
        return None
    return rows[-1] if kind == "ENTRY" else rows[0]


def _marker_reason(row, kind):
    """reason_code, reason_codes, band_id, entry_band_id for a marker, from the ledger row that decided it."""
    if row is None:
        return {"reason_code": None, "reason_codes": [], "band_id": None, "entry_band_id": None}
    if kind == "ENTRY":
        codes = [row["selected_strategy"]] if row.get("selected_strategy") else []
    else:
        codes = list(row.get("exit_reason_codes") or [])
    entry_band = row.get("entry_band") or {}
    return {"reason_code": codes[0] if codes else None, "reason_codes": codes, "band_id": row.get("band_id"),
            "entry_band_id": entry_band.get("band_id") if kind == "EXIT" else None}


def chart_trade_markers(instance, ledger):
    """Entry/exit markers: executed points from fills, plus the latest entry or
    exit decision that has not filled yet.

    Each marker says why it happened and in which band: an entry names the structure that was selected, an exit its
    reason codes, both the band of the deciding row (`band_id`; an exit also `entry_band_id`). A marker whose deciding row
    is not in the ledger window gets nulls, never a guess."""
    points = trade_points(attributed_fills(instance))
    markers, previous = [], None
    for point in points:
        deciding = _marker_row(ledger, point["type"], previous, point["time"])
        markers.append({
            "time": point["time"], "type": point["type"], "status": "FILLED",
            "label": f"{'Entry' if point['type'] == 'ENTRY' else 'Exit'} · {point['fills']} fill{'s' if point['fills'] != 1 else ''}",
            "ledger_row_id": deciding["id"] if deciding else None,
            **_marker_reason(deciding, point["type"]),
        })
        previous = point["time"]    # not last_time: an entry point's last_time runs on through the exit fills
    last_fill = points[-1]["last_time"] if points else None
    for row in ledger:
        if row["decision"] not in {"ENTERED", "EXITED"}:
            continue
        if last_fill is not None and row["time"] <= last_fill:
            break
        kind = "ENTRY" if row["decision"] == "ENTERED" else "EXIT"
        markers.append({
            "time": row["time"], "type": kind, "status": "PENDING",
            "label": f"{'Entry' if kind == 'ENTRY' else 'Exit'} signal · awaiting fill",
            "ledger_row_id": row["id"], **_marker_reason(row, kind),
        })
        break
    return sorted(markers, key=lambda item: item["time"])
