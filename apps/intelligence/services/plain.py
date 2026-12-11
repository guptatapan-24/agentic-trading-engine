"""Plain-English presentation helpers (readability redesign, REDESIGN_CONTRACTS.md section 5).

Everything here turns numbers that are ALREADY computed elsewhere (learning.py, stats.py, changepoint.py, the stored
PerformanceStat / CalibrationStat rows) into short template sentences. No statistical method or threshold is changed or
re-implemented: the Beta posterior, the permutation / sign-flip p-value, the Benjamini-Hochberg q-value and the
bootstrap intervals are read from the stored lesson. The one derived figure is the 95% credible interval of the stored
Beta posterior (its quantiles), shown as the "likely range".

The AI prompts keep receiving the technical fields; these strings are for people, and they are the AI-free fallback.
"""
import math
from datetime import datetime
from zoneinfo import ZoneInfo

DISPLAY_ZONE = "Asia/Kolkata"  # plain sections show IST (REDESIGN_PLAN section 2.5)
SYMBOLS = {"INR": "₹", "USD": "$"}

CONFIDENCE_LABELS = {
    "HYPOTHESIS": "Early hint",
    "SUPPORTED": "Looks real",
    "ESTABLISHED": "Proven",
    "REFUTED": "Didn't hold up",
    "RETIRED": "Didn't hold up",
}
PROOF_METHOD = "Beta posterior, permutation test, Benjamini-Hochberg"


# ------------------------------------------------------------------------------------------------
# formatting
# ------------------------------------------------------------------------------------------------
def _group_indian(digits):
    """'1234567' -> '12,34,567' (Indian grouping: last three digits, then pairs)."""
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    pairs = []
    while len(head) > 2:
        pairs.insert(0, head[-2:])
        head = head[:-2]
    if head:
        pairs.insert(0, head)
    return ",".join(pairs) + "," + tail


def fmt_amount(value, currency="INR"):
    """Absolute amount with 2 decimals and the currency's grouping, without a symbol: 123456.789 -> '1,23,456.79'."""
    number = abs(float(value or 0.0))
    whole, frac = f"{number:.2f}".split(".")
    grouped = _group_indian(whole) if currency == "INR" else f"{int(whole):,}"
    return f"{grouped}.{frac}"


def fmt_money(value, currency="INR"):
    """'₹1,23,456.79' (absolute value; callers say gained / lost)."""
    symbol = SYMBOLS.get(currency)
    amount = fmt_amount(value, currency)
    return f"{symbol}{amount}" if symbol else f"{currency} {amount}"


def fmt_signed_money(value, currency="INR"):
    """'+₹2,156.74' / '-₹1,200.00'."""
    sign = "-" if float(value or 0.0) < 0 else "+"
    return sign + fmt_money(value, currency)


def fmt_pct(value, digits=1):
    """A share already in percent: 71.43 -> '71.4%'. Trailing '.0' is dropped."""
    text = f"{float(value):.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def fmt_when(moment):
    """'8 Dec, 10:24 AM' in IST. Accepts a datetime or an ISO string; returns '' for nothing."""
    if moment is None:
        return ""
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment)
        except ValueError:
            return ""
    local = moment.astimezone(ZoneInfo(DISPLAY_ZONE))
    hour = local.hour % 12 or 12
    return f"{local.day} {local.strftime('%b')}, {hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def fmt_date(moment):
    """'3 Dec' in IST."""
    if moment is None:
        return ""
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment)
        except ValueError:
            return ""
    local = moment.astimezone(ZoneInfo(DISPLAY_ZONE))
    return f"{local.day} {local.strftime('%b')}"


def _num(value, digits=2):
    """Short number for sentences: 46.5300 -> '46.53', 28.0 -> '28'."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    try:
        text = f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)
    return text.rstrip("0").rstrip(".") if "." in text else text


# ------------------------------------------------------------------------------------------------
# metric key -> plain phrase (every key the lesson DSL accepts, see services/dsl.py)
# ------------------------------------------------------------------------------------------------
# Booleans: (phrase when true, phrase when false), written to follow "trades ...".
BOOL_PHRASES = {
    "story.against_model": ("entered against the model's advice", "entered in line with the model's advice"),
    "story.structure_complete": ("where every planned leg filled", "where not every planned leg filled"),
    "story.news_hit": ("with a clear market reaction to news while open", "with no clear market reaction to news while open"),
    "opt.snapshot_linked": ("whose entry evidence was linked directly", "whose entry evidence was matched by time only"),
    "outcome.is_closed": ("that are closed", "that are still open"),
    "ctx.available": ("with outside news and calendar data available", "without outside news and calendar data"),
    "ctx.event_in_hold": ("with a scheduled market event while open", "with no scheduled market event while open"),
    "ctx.macro_release_in_hold": ("with an economic data release while open", "with no economic data release while open"),
    "ctx.central_bank_in_hold": ("with a central-bank event while open", "with no central-bank event while open"),
    "ctx.earnings_within_dte": ("with company earnings before expiry", "with no company earnings before expiry"),
    "operator.profile_changed_during_hold": ("where the risk profile was changed while open",
                                             "where the risk profile was not changed while open"),
}
# Numbers and text: a noun phrase ("the entry score (RPS)") and an optional unit for the value.
NOUN_PHRASES = {
    "outcome.cost_bps": ("costs", "bps"),
    "outcome.net_return_bps": ("the net return", "bps"),
    "outcome.hold_seconds": ("the holding time", "s"),
    "outcome.hold_bars": ("the holding time", "bars"),
    "exec.fill_count": ("the number of fills", ""),
    "exec.slippage_bps_entry": ("entry slippage", "bps"),
    "exec.slippage_bps_exit": ("exit slippage", "bps"),
    "sizing.resize_ratio": ("the share of the planned size that risk approved", "ratio"),
    "context.prior_closed_episodes": ("the number of earlier trades", ""),
    "context.consecutive_losses_before": ("the losing streak before entry", "trades"),
    "path.mae_bps": ("the worst drawdown", "bps"),
    "path.mfe_bps": ("the best open profit", "bps"),
    "path.time_to_mfe_seconds": ("the time to the best point", "s"),
    "path.capture_ratio": ("the share of the best profit kept", "ratio"),
    "path.giveback_bps": ("the profit given back", "bps"),
    "path.whipsaw_count": ("the number of whipsaws", ""),
    "path.bars_used": ("the number of price bars", ""),
    "regime.realized_vol_20": ("recent realised volatility", ""),
    "regime.vol_pctile": ("the volatility percentile", "pctile"),
    "opt.entry_score": ("the entry score (RPS)", ""),
    "opt.rps_threshold": ("the entry score threshold", ""),
    "margin.rps": ("the entry score margin", ""),
    "margin.tqs": ("the trade-quality margin", ""),
    "margin.iv_score": ("the volatility-score margin", ""),
    "opt.tqs": ("trade quality (TQS)", ""),
    "opt.tqs_coverage": ("the share of the quality checklist measured", "ratio"),
    "opt.tqs_unmeasured_count": ("the number of unmeasured quality checks", ""),
    "opt.pop": ("the model's chance of profit", "prob"),
    "opt.breach_up": ("the chance of breaking above the range", "prob"),
    "opt.breach_down": ("the chance of breaking below the range", "prob"),
    "opt.iv_score": ("the volatility score", ""),
    "opt.iv_rank": ("the IV rank", ""),
    "opt.iv_percentile": ("the IV percentile", ""),
    "opt.size_multiplier": ("the model's size multiplier", ""),
    "opt.realized_fraction_of_max_profit": ("the share of the maximum profit realised", "ratio"),
    "opt.realized_fraction_of_max_loss": ("the share of the maximum loss realised", "ratio"),
    "opt.credit_capture": ("the share of the credit kept", "ratio"),
    "opt.round_trip_cost_over_credit": ("costs as a share of the credit", "ratio"),
    "opt.entry_fill_spread_seconds": ("the time between the first and last leg fill", "s"),
    "opt.structure_legs": ("the number of legs", ""),
    "entry.close": ("the price at entry", ""),
    "ctx.high_impact_events_in_hold": ("the number of high-impact events while open", ""),
    "ctx.days_to_central_bank_at_entry": ("the days to the next central-bank event at entry", "days"),
    "ctx.news_count_24h_before_entry": ("the number of news stories in the 24 hours before entry", ""),
    "ctx.news_burst_zscore": ("how unusual the news flow before entry was", "z"),
    "operator.hours_since_last_change_before_entry": ("the hours since the last settings change before entry", "h"),
    "operator.changes_during_hold": ("the number of settings changes while open", ""),
    "operator.manual_orders_during_hold": ("the number of manual orders while open", ""),
    "story.attr_time_pct_risk": ("the time-decay part of the result", "%risk"),
    "story.attr_price_pct_risk": ("the price-move part of the result", "%risk"),
    "story.attr_vol_pct_risk": ("the volatility part of the result", "%risk"),
    "story.giveback_pct": ("the share of the peak profit given back", "%"),
    "story.min_short_distance_pct": ("the closest approach to a sold strike", "%"),
    # text keys
    "exit.reason": ("the exit reason", "text"),
    "exit.subtype": ("the soft-exit type", "text"),
    "exec.entry_order_type": ("the entry order type", "text"),
    "exec.entry_origin": ("the entry order origin", "text"),
    "sizing.binding_constraint": ("the sizing limit that applied", "text"),
    "opt.selected_strategy": ("the option structure", "text"),
    "opt.decision_band": ("the model's decision band", "text"),
    "time.entry_bucket": ("the entry time (IST half hour)", "text"),
    "time.exit_bucket": ("the exit time (IST half hour)", "text"),
    "time.entry_weekday": ("the entry weekday", "text"),
    "asset_family": ("the asset type", "text"),
    "selection.risk_profile": ("the risk profile", "text"),
    "ctx.news_topic_in_hold": ("the news topics while open", "text"),
}
OP_WORDS = {"<": "below", "<=": "at most", ">": "above", ">=": "at least", "==": "", "!=": "not"}


def metric_phrase(key):
    """Plain noun phrase for any DSL metric key (indicator keys entry.<x> / exit.<x> are described generically)."""
    if key in NOUN_PHRASES:
        return NOUN_PHRASES[key][0]
    if key in BOOL_PHRASES:
        return BOOL_PHRASES[key][0]
    for prefix, label in (("entry.prev.", "the previous bar's {} at entry"), ("entry.", "{} at entry"), ("exit.", "{} at exit")):
        if key.startswith(prefix):
            return label.format(key[len(prefix):].replace("_", " ").upper() if len(key) - len(prefix) <= 4
                                else key[len(prefix):].replace("_", " "))
    return key.replace(".", " ").replace("_", " ")


def _value_text(key, value):
    unit = NOUN_PHRASES.get(key, ("", ""))[1]
    if isinstance(value, str):
        return value.replace("_", " ").lower() if value.isupper() else value
    if unit == "prob":
        return fmt_pct(float(value) * 100, 0)
    if unit in ("%", "%risk"):
        return fmt_pct(value, 1)
    if unit == "bps":
        return fmt_pct(float(value) / 100.0, 2)
    if unit == "ratio":
        return fmt_pct(float(value) * 100, 0)
    suffix = {"days": " days", "h": " hours", "s": " seconds", "bars": " bars", "trades": " trades"}.get(unit, "")
    return _num(value) + suffix


def condition_plain(cond):
    """One DSL condition as words that follow "trades": 'entered against the model's advice',
    'where the entry score (RPS) was below 40'."""
    key, op, value = cond.get("metric"), cond.get("op"), cond.get("value")
    if key in BOOL_PHRASES and isinstance(value, bool):
        truthy = value if op == "==" else (not value)
        return BOOL_PHRASES[key][0 if truthy else 1]
    noun = metric_phrase(key)
    if op == "in" and isinstance(value, list):
        values = ", ".join(_value_text(key, v) for v in value)
        return f"where {noun} was one of {values}"
    if key == "ctx.news_topic_in_hold" and isinstance(value, str) and op in ("==", "!="):
        topics = value.replace(",", ", ").replace("_", " ").lower() or "none"
        return f"where the news topics while open were {'' if op == '==' else 'not '}{topics}"
    word = OP_WORDS.get(op, op)
    joined = f"was {word} " if word else "was "
    return f"where {noun} {joined}{_value_text(key, value)}".replace("  ", " ")


def predicate_plain(predicate):
    """The whole predicate as one phrase: 'trades entered against the model's advice and where ...'."""
    if not isinstance(predicate, dict) or not predicate:
        return "trades"
    mode, conditions = next(iter(predicate.items()))
    parts = [condition_plain(c) for c in conditions or []]
    joiner = " and " if mode == "all" else " or "
    return "trades " + joiner.join(parts)


EFFECT_PHRASES = {
    ("outcome.net_return_bps", "negative"): ("tend to lose money", "lost money"),
    ("outcome.net_return_bps", "positive"): ("tend to make money", "made money"),
    ("outcome.cost_bps", "negative"): ("tend to cost less than other trades", "cost less than the others"),
    ("outcome.cost_bps", "positive"): ("tend to cost more than other trades", "cost more than the others"),
    ("path.capture_ratio", "positive"): ("tend to keep more of their best profit", "kept more of their best profit"),
    ("path.capture_ratio", "negative"): ("tend to keep less of their best profit", "kept less of their best profit"),
    ("path.mae_bps", "positive"): ("tend to see deeper drawdowns", "had deeper drawdowns"),
    ("path.mae_bps", "negative"): ("tend to see smaller drawdowns", "had smaller drawdowns"),
    ("path.mfe_bps", "positive"): ("tend to reach a higher peak profit", "reached a higher peak"),
    ("path.mfe_bps", "negative"): ("tend to reach a lower peak profit", "reached a lower peak"),
    ("exec.slippage_bps_entry", "positive"): ("tend to get worse entry fills", "got worse entry fills"),
    ("exec.slippage_bps_entry", "negative"): ("tend to get better entry fills", "got better entry fills"),
    ("exec.slippage_bps_exit", "positive"): ("tend to get worse exit fills", "got worse exit fills"),
    ("exec.slippage_bps_exit", "negative"): ("tend to get better exit fills", "got better exit fills"),
}


def effect_plain(effect):
    """(claim phrase, past-tense hit phrase) for an expected_effect."""
    key = ((effect or {}).get("outcome_metric"), (effect or {}).get("direction"))
    return EFFECT_PHRASES.get(key, ("tend to behave differently", "matched the pattern"))


def confidence_label(status):
    return CONFIDENCE_LABELS.get(str(status or "").upper(), "Early hint")


def beta_interval(alpha, beta, level=0.95):
    """Equal-tailed credible interval of the stored Beta posterior. None when the inputs are unusable."""
    try:
        if alpha is None or beta is None or alpha <= 0 or beta <= 0:
            return None
        from scipy.stats import beta as beta_dist

        tail = (1 - level) / 2
        return [round(float(beta_dist.ppf(tail, alpha, beta)), 4), round(float(beta_dist.ppf(1 - tail, alpha, beta)), 4)]
    except Exception:
        return None


def _round(value, digits=4):
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) or math.isinf(out) else round(out, digits)


def lesson_plain(lesson, fdr_q=None):
    """{plain_title, plain_summary, confidence_label, proof} for one Lesson row, from its stored statistics."""
    if fdr_q is None:
        try:
            from .learning import thresholds

            fdr_q = thresholds()["fdr_q"]
        except Exception:
            fdr_q = 0.10
    claim, hit_phrase = effect_plain(lesson.expected_effect)
    subject = predicate_plain(lesson.predicate)
    title = f"{subject[0].upper()}{subject[1:]} {claim}."
    n = int((lesson.support_n or 0) + (lesson.contradict_n or 0))
    hits = int(lesson.support_n or 0)
    rate = round(hits / n, 4) if n else None
    interval = beta_interval(lesson.beta_alpha, lesson.beta_beta)
    posterior = _round(lesson.beta_alpha / (lesson.beta_alpha + lesson.beta_beta)) if (lesson.beta_alpha and lesson.beta_beta) else None
    effect_interval = None
    if lesson.effect_ci_low is not None and lesson.effect_ci_high is not None:
        effect_interval = [_round(lesson.effect_ci_low, 2), _round(lesson.effect_ci_high, 2)]
    proof = {"n": n, "hits": hits, "rate": rate, "interval": interval, "effect_bps": _round(lesson.effect_size, 2),
             "effect_interval_bps": effect_interval, "q_value": _round(lesson.q_value), "p_value": _round(lesson.p_value),
             "posterior": posterior, "forward_n": int(lesson.n_forward or 0), "method": PROOF_METHOD}
    sentences = []
    if n == 0:
        sentences.append("No later trade has matched yet; the trade that suggested it does not count.")
    else:
        sentences.append(f"In {n} matching trade{'s' if n != 1 else ''}, {hits} {hit_phrase} ({fmt_pct(rate * 100, 0)}).")
        if interval is not None:
            sentences.append(f"Likely range {fmt_pct(interval[0] * 100, 0)[:-1]}–{fmt_pct(interval[1] * 100, 0)}.")
        if lesson.effect_size is not None and lesson.expected_effect.get("outcome_metric") == "outcome.net_return_bps":
            sentences.append(f"Average return of these trades: {lesson.effect_size / 100.0:+.2f}%"
                             + (f" (range {lesson.effect_ci_low / 100.0:+.2f}% to {lesson.effect_ci_high / 100.0:+.2f}%)."
                                if effect_interval else "."))
        elif lesson.effect_size is not None:
            sentences.append(f"Difference from the other trades: {lesson.effect_size / 100.0:+.2f}%"
                             + (f" (range {lesson.effect_ci_low / 100.0:+.2f}% to {lesson.effect_ci_high / 100.0:+.2f}%)."
                                if effect_interval else "."))
        if lesson.q_value is None:
            sentences.append("Too few trades to test it against chance yet.")
        elif lesson.q_value <= fdr_q:
            sentences.append("Checked against false alarms from testing many ideas at once.")
        else:
            sentences.append("It could still be a false alarm from testing many ideas at once.")
    status = str(lesson.status)
    if status in ("REFUTED", "RETIRED"):
        sentences.insert(0, "This did not hold up." if status == "REFUTED" else "Dropped: no matching trade for a long time.")
    elif status == "ESTABLISHED":
        sentences.append(f"Confirmed on {int(lesson.n_forward or 0)} later trades.")
    elif status == "HYPOTHESIS":
        sentences.append("One trade is never proof; this is an idea being tested.")
    return {"plain_title": title, "plain_summary": " ".join(sentences), "confidence_label": confidence_label(status),
            "proof": proof}


# ------------------------------------------------------------------------------------------------
# learning feed, change points, performance, calibration
# ------------------------------------------------------------------------------------------------
def feed_plain(event, lesson=None):
    """{plain_title, plain_summary} (+ confidence_label when a lesson is attached) for one LearningEvent."""
    payload = event.payload or {}
    kind = str(event.type)
    lesson_bits = lesson_plain(lesson) if lesson is not None else None
    about = lesson_bits["plain_title"] if lesson_bits else (payload.get("statement") or "a lesson")
    titles = {
        "LESSON_CREATED": f"New idea to test: {about}",
        "LESSON_REINFORCED": f"A trade backed up: {about}",
        "LESSON_CONTRADICTED": f"A trade went against: {about}",
        "LESSON_PROMOTED": f"Lesson now '{confidence_label(payload.get('to'))}': {about}",
        "LESSON_RETIRED": f"Lesson dropped: {about}",
        "STAT_SHIFT": "Strategy results shifted",
        "CALIBRATION_SHIFT": "The model's chances shifted against what happened",
        "SUGGESTION_RESOLVED": "An experiment finished",
        "CHANGE_POINT": "Edge monitor alarm",
    }
    out = {"plain_title": titles.get(kind, kind.replace("_", " ").capitalize())}
    if kind == "CHANGE_POINT":
        out["plain_summary"] = str(payload.get("note") or "")
    elif lesson_bits:
        out["plain_summary"] = lesson_bits["plain_summary"]
    else:
        n = payload.get("n")
        out["plain_summary"] = f"Based on {n} trades." if n is not None else ""
    if lesson_bits:
        out["confidence_label"] = lesson_bits["confidence_label"]
    return out


def changepoint_plain(state, after_mean_bps=None):
    """{plain_title, plain_summary} for one ChangePointState row. `after_mean_bps` (optional) is the average net return of
    the trades from the estimated change onwards, read from stored metrics by the caller."""
    status, metric, n = str(state.status), str(state.metric), int(state.n or 0)
    when = fmt_date(state.change_at)
    base = state.baseline_mean
    if status == "INSUFFICIENT":
        return {"plain_title": "Not enough trades yet to judge a trend",
                "plain_summary": f"{n} trade{'s' if n != 1 else ''} so far. {state.note or ''}".strip()}
    if metric == "POP_CALIBRATION":
        if status == "EDGE_DECAY":
            return {"plain_title": f"The model's chance of profit became too optimistic{' from ' + when if when else ''}",
                    "plain_summary": f"Over {n} trades, fewer trades won than the model expected (CUSUM alarm). A flag to look at, not proof."}
        if status == "EDGE_IMPROVEMENT":
            return {"plain_title": f"Trades started winning more often than the model expected{' from ' + when if when else ''}",
                    "plain_summary": f"Over {n} trades (CUSUM alarm). A flag to look at, not proof."}
        return {"plain_title": "The model's chance of profit is holding steady",
                "plain_summary": f"Over {n} trades, wins stayed in line with the model's chances."}
    base_text = f"{base / 100.0:+.2f}%" if base is not None else None
    after_text = f"{after_mean_bps / 100.0:+.2f}%" if after_mean_bps is not None else None
    if status in ("EDGE_DECAY", "EDGE_IMPROVEMENT"):
        verb = "worse" if status == "EDGE_DECAY" else "better"
        title = f"Results got {verb}{' from ' + when if when else ''}"
        if base_text and after_text:
            move = "fell" if status == "EDGE_DECAY" else "rose"
            summary = f"Average return per trade {move} from {base_text} to {after_text} (CUSUM alarm, {n} trades)."
        elif base_text:
            summary = f"Later trades ran {'below' if status == 'EDGE_DECAY' else 'above'} the first {state.reference_n} trades' average of {base_text} per trade (CUSUM alarm, {n} trades)."
        else:
            summary = f"CUSUM alarm over {n} trades."
        return {"plain_title": title, "plain_summary": summary + " A flag to look at, not proof."}
    return {"plain_title": "No sustained change in results",
            "plain_summary": f"Over {n} trades, results stayed close to the first {state.reference_n} trades"
                             + (f" (average {base_text} per trade)." if base_text else ".")}


def performance_plain(row):
    """One sentence for a PerformanceStat row (per currency, never mixed)."""
    n, wins = int(row.n or 0), int(row.wins or 0)
    slice_bits = [b for b in (row.strategy_key, row.instrument, row.mode, row.regime, row.structure, row.risk_profile,
                              row.context.replace("_", " ").lower() if row.context else "") if b]
    scope = " · ".join(slice_bits) if slice_bits else "All trades"
    if n == 0:
        return f"{scope}: no closed trades yet."
    text = f"{scope}: {n} trade{'s' if n != 1 else ''}, {wins} won ({fmt_pct(wins / n * 100, 0)})."
    if row.mean_return_bps is not None:
        text += f" Average return {row.mean_return_bps / 100.0:+.2f}% per trade"
        if row.ci_low is not None and row.ci_high is not None:
            text += f" (range {row.ci_low / 100.0:+.2f}% to {row.ci_high / 100.0:+.2f}%)"
        text += "."
    try:
        total = float(row.sum_net_pnl)
        text += f" Net {'gain' if total >= 0 else 'loss'} {fmt_money(total, row.currency)}."
    except (TypeError, ValueError):
        pass
    if n < 8:
        text += " Too few trades to trust yet."
    return text


def calibration_plain(row):
    """'When the model said about 20–30% chance of profit, 3 of 12 trades (25%) were profitable.'"""
    n = int(row.n or 0)
    what = "chance of profit" if str(row.metric).upper() == "POP" else f"{str(row.metric).lower()} chance"
    if n == 0 or row.observed_rate is None:
        return f"No trades yet for this {what} range."
    hits = int(round(row.observed_rate * n))
    observed = fmt_pct(row.observed_rate * 100, 0)
    if str(row.bin).upper() == "ALL":
        text = (f"Across all {n} trades the model's average {what} was "
                f"{fmt_pct((row.predicted_mean or 0) * 100, 0)}; {hits} were profitable ({observed}).")
        if row.brier is not None:
            text += f" Brier score {row.brier:.3f} (0 is perfect, lower is better)."
    else:
        try:
            low, high = (float(x) for x in str(row.bin).split("-"))
            band = f"about {fmt_pct(low * 100, 0)[:-1]}–{fmt_pct(high * 100, 0)}"
        except ValueError:
            band = str(row.bin)
        text = f"When the model said {band} {what}, {hits} of {n} trades ({observed}) were profitable."
    if n < 10:
        text += " Small sample: shown for transparency only."
    return text
