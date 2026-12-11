"""Full trade report (Phase 4C, v3 since the readability redesign): a generic section/block structure, rendered to JSON,
Markdown, HTML and PDF. Numbers come from stored deterministic values only (the trade story is code-computed); model
text is clearly labelled. Version 3 puts a plain-English summary first (verdict, reasons, next steps, key numbers, P&L
chart, news) and folds the technical sections behind it (contract §4).
"""
from decimal import Decimal

from apps.intelligence.models import EpisodeLiveSnapshot, LiveAlert, TradeEpisode, TradeReview

from . import explain as explain_module

REPORT_VERSION = "3"
CHART_MAX_POINTS = 400
PROFILE_LABELS = {"rps_threshold": "RPS entry floor", "rps_iv_score_threshold": "RPS IV score threshold",
                  "rps_tqs_threshold": "RPS TQS threshold", "one_entry_per_expiry": "One entry per expiry"}
NOT_CAPTURED = ("Not captured: this trade closed before the operator's selections and inputs were recorded, "
                "and they cannot be reconstructed.")


def _money(value, currency):
    return f"{Decimal(value).normalize():f} {currency}"


def kv(rows):
    return {"type": "kv", "rows": [{"label": k, "value": v} for k, v in rows if v not in (None, "")]}


def table(columns, rows):
    return {"type": "table", "columns": columns, "rows": rows}


def text(value):
    return {"type": "text", "text": value}


def bullets(items):
    return {"type": "list", "items": list(items)}


GATES = [("margin.rps", "RPS vs threshold", "opt.entry_score", "opt.rps_threshold"),
         ("margin.tqs", "TQS vs threshold", "opt.tqs", None),
         ("margin.iv_score", "IV score vs threshold", "opt.iv_score", None)]


def _parameters_section(episode, metrics, pack):
    params = pack.get("params") or {}
    shown = [(k, v) for k, v in sorted(params.items()) if not isinstance(v, (dict, list))]
    blocks = [table(["Parameter", "Value"], [[k, str(v)] for k, v in shown])]
    margins = []
    for key, label, value_key, threshold_key in GATES:
        if metrics.get(key) is not None:
            tail = f" ({metrics[value_key]} against {metrics[threshold_key]})" if threshold_key and metrics.get(threshold_key) is not None and metrics.get(value_key) is not None else ""
            margins.append(f"{label}: margin {metrics[key]:+g}{tail}")
    if metrics.get("opt.decision_band"):
        margins.append(f"Decision band: {metrics['opt.decision_band']} (the engine does not enforce band sizing)")
    if margins:
        blocks.append(text("How close the entry was to its gates"))
        blocks.append(bullets(margins))
    if metrics.get("opt.tqs_unmeasured"):
        blocks.append(text("Score components left out because they could not be measured (neutral): "
                           + metrics["opt.tqs_unmeasured"] + f" (TQS rests on {metrics.get('opt.tqs_coverage', 'n/a')} of its weight)."))
    run_config = pack.get("run_config") or {}
    if run_config:
        flags = run_config.get("data_source_flags") or {}
        blocks.append(kv([("Remote feature database", "on" if flags.get("remote_feature_db") else "off"),
                          ("Option chain provider", flags.get("option_chain_provider")),
                          ("Delayed data", "yes" if flags.get("delayed_data") else "no"),
                          ("Option pre-trade risk", "on" if flags.get("option_pretrade_risk_enabled", True) else "OFF"),
                          ("Parameter hash", (run_config.get("parameter_hash") or "")[:12]),
                          ("Operator intent note", run_config.get("intent_note"))]))
        regime = run_config.get("regime_at_activation") or {}
        if regime.get("available"):
            blocks.append(text(f"Volatility regime at activation: realised-vol percentile {regime.get('vol_pctile'):.0f} "
                               f"({regime.get('bars')} bars)." if regime.get("vol_pctile") is not None else "Regime measured."))
    return {"id": "parameters", "title": "Parameters used", "blocks": blocks}


def _operator_pack(episode, pack):
    """The frozen operator block; for a trade still open it is read live from the stored rows."""
    if pack.get("operator"):
        return pack["operator"]
    if episode.status != "OPEN":
        return {}
    try:
        from apps.strategies.models import StrategyInstance

        from .evidence import operator_block

        instance = (StrategyInstance.objects.select_related("definition", "instrument")
                    .filter(pk=episode.instance_id).first())
        if instance is not None:
            return operator_block(instance, episode.opened_at, None, episode.instrument_symbol)
    except Exception:
        pass
    return {}


def _context_pack(episode, pack):
    """The frozen context block; for a trade still open it is read live from stored items."""
    if "context" in pack:
        return pack["context"]
    if episode.status != "OPEN":
        return None
    try:
        from apps.strategies.models import StrategyInstance

        from .context_view import compute

        instance = StrategyInstance.objects.select_related("definition", "instrument").filter(pk=episode.instance_id).first()
        return compute(instance, episode.opened_at, None)["block"] if instance is not None else None
    except Exception:
        return None


def _context_section(context, metrics):
    title = "Outside context around this trade"
    if context is None:
        return {"id": "context", "title": title, "blocks": [text("Not captured: this trade closed before outside context was collected, "
                                                             "and it cannot be reconstructed.")]}
    if not context.get("available"):
        return {"id": "context", "title": title, "blocks": [text(f"Not available: {context.get('reason') or 'no context was stored'}.")]}
    blocks = [kv([("Event inside the holding period", "yes" if metrics.get("ctx.event_in_hold") else "no"),
                  ("High-impact events inside the holding period", metrics.get("ctx.high_impact_events_in_hold")),
                  ("Central-bank event inside the holding period", "yes" if metrics.get("ctx.central_bank_in_hold") else "no"),
                  ("Days to the next central-bank event at entry", metrics.get("ctx.days_to_central_bank_at_entry")),
                  ("Earnings inside the holding period", "yes" if metrics.get("ctx.earnings_within_dte") else "no"),
                  ("Stories in the 24 hours before entry", metrics.get("ctx.news_count_24h_before_entry")),
                  ("News volume vs its 30-day norm (z-score)", metrics.get("ctx.news_burst_zscore") if metrics.get("ctx.news_burst_zscore") is not None
                   else "not enough history yet")])]
    hidden_ids = _not_relevant_ids(context)
    hidden = 0
    for label, key in (("Known when the trade was entered (last 24 hours)", "known_at_entry"), ("Scheduled after entry", "scheduled_after_entry"),
                       ("Arrived or happened while the trade was open", "during_hold")):
        lines = context.get(key) or []
        kept = [line for line in lines if line.get("id") not in hidden_ids]
        hidden += len(lines) - len(kept)
        rows = [[explain_module.ist(line["at"]), line["source"], line["kind"].lower(), line["impact"] or "", line["title"]] for line in kept]
        blocks += [text(label), table(["Time (IST)", "Source", "Kind", "Impact", "Item"], rows) if rows else text("Nothing stored for this window.")]
    if hidden:
        blocks.append(text(f"{hidden} stored item(s) tagged as not relevant to this market are hidden here; they stay in the stored record."))
    blocks.append(text("Items are shown as published. One trade can show that an event was present, not that it caused the result: "
                       "that needs many trades (the learning loop tests it)."))
    return {"id": "context", "title": title, "blocks": blocks}


def _not_relevant_ids(context):
    """Ids of context items tagged NOT_RELEVANT (only once relevance tags exist; untagged items are always shown)."""
    ids = [line.get("id") for key in ("known_at_entry", "scheduled_after_entry", "during_hold") for line in (context.get(key) or [])
           if line.get("id") is not None]
    if not ids:
        return set()
    try:
        from apps.intelligence.models import ContextItem

        if "relevance" not in {f.name for f in ContextItem._meta.get_fields()}:
            return set()
        return set(ContextItem.objects.filter(pk__in=ids, relevance="NOT_RELEVANT").values_list("pk", flat=True))
    except Exception:
        return set()


def _playbook_section(review):
    """'What to try next time': measurement plans from this trade, never instructions. None when there are none."""
    from . import dsl

    rows = []
    for s in review.suggestions.filter(kind="EXPERIMENT").order_by("pk"):
        info = s.experiment or {}
        history = (info.get("history_check") or {}).get("verdict", "")
        conditions = " AND ".join(f"{c['metric']} {c['op']} {c['value']}" for c in (info.get("predicate") or {}).get("all", []))
        rows.append([f"{info.get('title')}: {info.get('try')}", f"{info.get('metric', '').replace('outcome.', '')} when [{conditions}] versus when not",
                     info.get("min_n"), history, f"{s.status.lower()} (id {s.pk})"])
    if not rows:
        return None
    return {"id": "playbook", "title": "What to try next time (measurement plans, hypotheses, nothing is changed)", "blocks": [
        text("Each plan compares trades with and without a condition that looked relevant here. None of them is advice: they say how many "
             "matching trades are needed before a difference should be believed, and the history column shows what your past trades already say."),
        table(["Plan", "What is compared", "Matching trades needed", "History on past trades", "Status"], rows)]}


def _selection_section(operator):
    selection = operator.get("selection") or {}
    if not selection:
        return {"id": "selection", "title": "What you selected", "blocks": [text(NOT_CAPTURED)]}
    profile = selection.get("risk_profile") or {}
    rows = [("Ticker", selection.get("ticker")),
            ("Exchange", " / ".join(x for x in (selection.get("exchange"), selection.get("primary_exchange")) if x)),
            ("Currency", selection.get("currency")), ("Asset class", selection.get("asset_class")),
            ("Strategy", f"{selection.get('strategy_name')} ({selection.get('strategy_key')})"),
            ("Timeframe (duration)", selection.get("timeframe")), ("Execution mode", selection.get("execution_mode")),
            ("Portfolio", f"#{selection['portfolio_id']}" if selection.get("portfolio_id") is not None else None),
            ("Risk profile", profile.get("name") or "none (parameters entered individually)")]
    blocks = [kv(rows)]
    sets = profile.get("sets")
    if profile.get("name") and sets:
        blocks.append(text(f"What the {profile['name']} profile sets"))
        blocks.append(table(["Setting", "Value"], [[PROFILE_LABELS.get(k, k), "Yes" if v is True else "No" if v is False else str(v)]
                                                    for k, v in sets.items()]))
        if profile.get("in_sync") is False:
            blocks.append(text("The strategy's running parameters no longer equal this profile's values."))
    target = {k: v for k, v in (selection.get("target_configuration") or {}).items() if k != "risk_profile"}
    if target:
        blocks.append(text("Other selections (target configuration)"))
        blocks.append(table(["Key", "Value"], [[k, str(v)] for k, v in sorted(target.items())]))
    return {"id": "selection", "title": "What you selected", "blocks": blocks}


def _inputs_section(operator, selection_known):
    if not selection_known:
        return {"id": "inputs", "title": "Your inputs around this trade", "blocks": [text(NOT_CAPTURED)]}
    events = operator.get("events") or []
    facts = [("Hours between the last settings change and entry", operator.get("hours_since_last_change_before_entry")),
             ("Settings changes while the trade was open", operator.get("changes_during_hold")),
             ("Risk profile changed while open", "yes" if operator.get("profile_changed_during_hold") else "no"),
             ("Manual orders while open", operator.get("manual_orders_during_hold")),
             ("Actions while open", ", ".join(operator.get("actions_during_hold") or []) or None)]
    blocks = [kv([(k, v) for k, v in facts if v is not None])]
    if not events:
        blocks.append(text("No operator inputs were journalled for this trade."))
        return {"id": "inputs", "title": "Your inputs around this trade", "blocks": blocks}
    rows = []
    for e in events:
        if e["type"] == "INSTANCE_UPDATED":
            detail = "; ".join(f"{k}: {a} -> {b}" for k, (a, b) in (e.get("changes") or {}).items()) or "settings changed"
            detail = f"version {e.get('version')}: {detail}"
        elif e["type"] == "INSTANCE_CREATED":
            detail = f"version {e.get('version')} created; risk profile {e.get('risk_profile') or 'none'}"
        elif e["type"] == "INSTANCE_ACTION":
            detail = f"{e.get('action')} ({e.get('status')})"
        elif e["type"] == "MANUAL_ORDER":
            detail = f"{e.get('side')} {e.get('quantity')} {e.get('symbol')} ({e.get('order_type')})"
        elif e["type"] == "NOTE":
            detail = f'note (quoted operator text): "{e.get("note")}"'
        else:
            detail = ", ".join(f"{k} {v}" for k, v in e.items() if k not in ("at", "type", "actor"))
        rows.append([e["at"], e["type"].replace("_", " ").lower(), e.get("actor"), detail])
    blocks.append(table(["Time", "What", "Who", "Detail"], rows))
    return {"id": "inputs", "title": "Your inputs around this trade", "blocks": blocks}


def _alert_groups(alerts):
    """One row per alert (rule + text), with first/last seen and how many times it was seen."""
    groups = {}
    for alert in alerts:
        key = (alert.rule_id, alert.text)
        group = groups.get(key)
        if group is None:
            groups[key] = {"rule_id": alert.rule_id, "severity": alert.severity, "text": alert.text, "first_seen": alert.first_seen,
                           "last_seen": alert.last_seen, "count": alert.occurrences or 1}
        else:
            group["first_seen"] = min(group["first_seen"], alert.first_seen)
            group["last_seen"] = max(group["last_seen"], alert.last_seen)
            group["count"] += alert.occurrences or 1
    return sorted(groups.values(), key=lambda g: g["first_seen"])


def _timeline(episode, pack, snapshots, alert_groups):
    events = []
    ev = pack.get("decision_evidence") or {}
    if ev.get("entry_signal_type"):
        events.append((episode.opened_at.isoformat(), "Signal", f"{ev['entry_signal_type']}: {ev.get('entry_reason', '')}"))
    sizing = (pack.get("execution") or {}).get("sizing")
    if sizing:
        events.append((episode.opened_at.isoformat(), "Sizing", f"binding constraint {sizing['binding_constraint']}, "
                       f"target {sizing['target_quantity']} approved {sizing['approved_quantity']}"))
    for check in (pack.get("execution") or {}).get("risk_checks", []):
        events.append((episode.opened_at.isoformat(), "Risk", f"{check['check']}: {check['decision']} ({check['reason']})"))
    for fill in (pack.get("execution") or {}).get("fills", []):
        ref = f", reference {fill['reference_price']}" if fill.get("reference_price") else ""
        events.append((fill["executed_at"], "Fill", f"{fill['symbol']} {fill['quantity']} @ {fill['price']}{ref}, "
                       f"commission {fill['commission']}, {fill.get('order_type') or '?'} order"))
    if snapshots:
        best = max(snapshots, key=lambda s: s.mark_pnl or Decimal(-10**18))
        worst = min(snapshots, key=lambda s: s.mark_pnl or Decimal(10**18))
        events.append((best.observed_at.isoformat(), "Live", f"best open mark P&L {Decimal(best.mark_pnl).normalize():f}"))
        events.append((worst.observed_at.isoformat(), "Live", f"worst open mark P&L {Decimal(worst.mark_pnl).normalize():f}"))
    for group in alert_groups:
        seen = (f" (seen {group['count']}x, first {explain_module.ist(group['first_seen'])}, last {explain_module.ist(group['last_seen'])} IST)"
                if group["count"] > 1 or group["last_seen"] != group["first_seen"] else "")
        events.append((group["first_seen"].isoformat(), f"Alert {group['severity']}", group["text"] + seen))
    if episode.closed_at:
        events.append((episode.closed_at.isoformat(), "Exit", f"{episode.exit_reason or 'unknown'}"
                       + (f" ({episode.exit_subtype})" if episode.exit_subtype else "")))
    events.sort(key=lambda e: str(e[0]))
    block = table(["Time (IST)", "Event", "Detail"], [[explain_module.ist(e[0]), e[1], e[2]] for e in events])
    block["iso_times"] = [explain_module.iso_seconds(e[0]) for e in events]  # raw UTC (technical), one per row
    return block


def _learned_blocks(episode, review):
    from apps.intelligence.models import LearningEvent

    events = list(LearningEvent.objects.filter(episode=episode).order_by("pk"))
    blocks = []
    created = [e.payload.get("statement") for e in events if e.type == "LESSON_CREATED"]
    reinforced = [e.payload for e in events if e.type == "LESSON_REINFORCED"]
    contradicted = [e.payload for e in events if e.type == "LESSON_CONTRADICTED"]
    if created:
        blocks += [text("New lesson hypotheses proposed by this trade (tested on later trades, not yet evidence):"), bullets(created)]
    if reinforced:
        blocks += [text("Existing lessons this trade supported:"),
                   bullets(f"{p.get('statement')} (now {p.get('status')}, n = {p.get('n')})" for p in reinforced)]
    if contradicted:
        blocks += [text("Existing lessons this trade contradicted:"),
                   bullets(f"{p.get('statement')} (now {p.get('status')}, n = {p.get('n')})" for p in contradicted)]
    if not blocks:
        blocks.append(text("Nothing was learned that changes a lesson: no lesson matched this trade and none was proposed."
                           if review is not None else "The learning loop runs after the trade is closed and reviewed."))
    blocks.append(text("A lesson only counts as established after many trades, confirmed on later trades; one trade is never proof."))
    return blocks


def section(section_id, title, blocks, importance, default_open=None):
    """Contract §4: every section carries `importance` (primary | secondary | technical) and `default_open`."""
    return {"id": section_id, "title": title, "importance": importance,
            "default_open": (importance == "primary") if default_open is None else default_open, "blocks": blocks}


def _num(value):
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def _tone(value):
    value = _num(value)
    return "neutral" if value is None or value == 0 else "positive" if value > 0 else "negative"


STRATEGY_NAMES = {"IRON_CONDOR": "Iron condor", "IRON_BUTTERFLY": "Iron butterfly", "CALL_CREDIT_SPREAD": "Call credit spread",
                  "PUT_CREDIT_SPREAD": "Put credit spread", "SHORT_STRANGLE": "Short strangle", "SHORT_STRADDLE": "Short straddle"}


def _subtitle(episode, story):
    structure = (story or {}).get("structure") or {}
    strategy = structure.get("strategy")
    parts = [episode.instance_name, STRATEGY_NAMES.get(strategy, str(strategy).replace("_", " ").capitalize()) if strategy else episode.strategy_key,
             episode.instrument_symbol, episode.execution_mode]
    outcome = (story or {}).get("outcome") or {}
    if episode.status == "OPEN":
        parts.append("open" + (f", {outcome['days_to_expiry']} days to expiry" if outcome.get("days_to_expiry") is not None else ""))
    else:
        parts.append(f"{episode.status.lower()} {explain_module.ist(episode.closed_at)} IST" if episode.closed_at else episode.status.lower())
    if structure.get("planned_legs") and structure.get("complete") is False:
        parts.append(f"incomplete: {structure.get('filled_legs')} of {structure.get('planned_legs')} legs filled")
    return " · ".join(str(p) for p in parts if p)


def _explain_for(episode, review, story):
    """The latest review's explanation for a closed trade; the code-written "so far" story otherwise."""
    if episode.status != "OPEN":
        stored = explain_module.latest_explain(review)
        if stored:
            return stored
    return explain_module.template_explain(story)


def _reason_items(explain, story):
    reasons = {r["code"]: r for r in explain_module.story_reasons(story)}
    currency = (story or {}).get("currency")
    items = []
    for item in explain.get("why") or []:
        reason = reasons.get(item.get("reason_code"), {})
        items.append({"direction": item.get("direction"), "text": item.get("text"), "impact": _num(reason.get("impact")),
                      "currency": reason.get("currency") or currency, "confidence": reason.get("confidence"), "code": item.get("reason_code")})
    return items


def _verdict_block(episode, explain, story):
    outcome = (story or {}).get("outcome") or {}
    value = outcome.get("net_pnl") if story.get("available") and outcome.get("net_pnl") is not None else episode.net_pnl
    basis = outcome.get("basis") if story.get("available") and outcome.get("basis") else ("MARK" if episode.status == "OPEN" else episode.pnl_basis)
    so_far = episode.status == "OPEN"
    code = explain.get("verdict") or "NOT_ENOUGH_INFO"
    return {"type": "verdict", "verdict": code, "label": explain_module.verdict_label(code, so_far), "headline": explain.get("headline"),
            "so_far": so_far, "source": explain.get("source") or "TEMPLATE",
            "result": {"value": _num(value), "currency": episode.currency, "basis": basis},
            "status": episode.status, "flags": sorted(episode.data_quality_flags or []), "subtitle": _subtitle(episode, story)}


def _summary_section(episode, explain, story):
    blocks = [_verdict_block(episode, explain, story)]
    items = _reason_items(explain, story)
    if items:
        blocks.append({"type": "reasons", "title": "Why" + (" so far" if episode.status == "OPEN" else ""), "items": items})
    elif not story.get("available"):
        blocks.append(text(f"The plain-English story is not available for this trade: {story.get('reason') or 'unknown reason'}."))
    else:
        blocks.append(text("No cause could be measured from the stored data, so the reason is unclear."))
    steps = list(explain.get("next_time") or (story.get("next_time_template") or []))
    if steps:
        blocks.append({"type": "steps", "title": "What to do next time", "items": [str(s) for s in steps[:3]]})
    label = "AI-written · checked" if explain.get("source") == "AI" else "Auto-summary (written by code from the stored numbers)"
    blocks.append(text(label))
    return section("summary", "Summary", blocks, "primary")


def _stat_strip(episode, story, metrics):
    outcome = (story or {}).get("outcome") or {}
    decision = (story or {}).get("decision") or {}
    cur = episode.currency
    open_ = episode.status == "OPEN"
    net = outcome.get("net_pnl") if outcome.get("net_pnl") is not None else episode.net_pnl
    items = [{"label": "P&L now" if open_ else "Net P&L", "value": _num(net), "unit": cur, "currency": cur, "tone": _tone(net),
              "hint": "marked to the latest prices" if open_ else "after costs"}]
    if outcome.get("best_pnl") is not None:
        items.append({"label": "Best point", "value": _num(outcome["best_pnl"]), "unit": cur, "currency": cur, "tone": _tone(outcome["best_pnl"]),
                      "hint": explain_module.ist(outcome.get("best_at")) or None})
    if outcome.get("worst_pnl") is not None:
        items.append({"label": "Worst point", "value": _num(outcome["worst_pnl"]), "unit": cur, "currency": cur, "tone": _tone(outcome["worst_pnl"]),
                      "hint": explain_module.ist(outcome.get("worst_at")) or None})
    pop = decision.get("pop") if decision.get("pop") is not None else metrics.get("opt.pop")
    if pop is not None and _num(pop) is not None:
        items.append({"label": "Chance of profit at entry", "value": round(_num(pop) * 100, 1), "unit": "%", "tone": "neutral",
                      "hint": "the model's estimate when the trade was entered"})
    if outcome.get("pct_of_max_profit") is not None:
        items.append({"label": "Share of max profit", "value": _num(outcome["pct_of_max_profit"]), "unit": "%", "tone": _tone(outcome["pct_of_max_profit"])})
    if outcome.get("giveback_pct") is not None:
        give = _num(outcome["giveback_pct"])
        items.append({"label": "Profit given back", "value": give, "unit": "%", "tone": "warning" if give is not None and give > 25 else "neutral",
                      "hint": "share of the peak profit that was given back"})
    if outcome.get("days_to_expiry") is not None:
        items.append({"label": "Days to expiry", "value": outcome["days_to_expiry"], "unit": "days", "tone": "neutral"})
    items.append({"label": "Costs", "value": _num(episode.commissions), "unit": cur, "currency": cur, "tone": "neutral"})
    return {"type": "stat_strip", "items": items}


def _thin(points, limit=CHART_MAX_POINTS):
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / (limit - 1)
    picked = [points[round(i * step)] for i in range(limit - 1)] + [points[-1]]
    out, seen = [], set()
    for point in picked:
        if point["t"] not in seen:
            seen.add(point["t"])
            out.append(point)
    return out


def _chart(episode, snapshots, alert_groups, news, story):
    points = [{"t": explain_module.iso_seconds(s.observed_at), "v": float(s.mark_pnl)} for s in snapshots if s.mark_pnl is not None]
    markers = [{"t": explain_module.iso_seconds(episode.opened_at), "kind": "entry", "label": f"Entry {explain_module.ist(episode.opened_at)}"}]
    for group in alert_groups:
        markers.append({"t": explain_module.iso_seconds(group["first_seen"]), "kind": "alert", "label": group["text"][:80]})
    for item in news:
        if item.get("published_at"):
            markers.append({"t": explain_module.iso_seconds(item["published_at"]), "kind": "news", "label": str(item.get("title") or "")[:80]})
    if snapshots:
        valued = [s for s in snapshots if s.mark_pnl is not None]
        if valued:
            best = max(valued, key=lambda s: s.mark_pnl)
            worst = min(valued, key=lambda s: s.mark_pnl)
            markers.append({"t": explain_module.iso_seconds(best.observed_at), "kind": "peak",
                            "label": f"Best {explain_module.signed_money(best.mark_pnl, episode.currency)}"})
            markers.append({"t": explain_module.iso_seconds(worst.observed_at), "kind": "worst",
                            "label": f"Worst {explain_module.signed_money(worst.mark_pnl, episode.currency)}"})
    if episode.closed_at:
        markers.append({"t": explain_module.iso_seconds(episode.closed_at), "kind": "exit", "label": f"Exit {explain_module.ist(episode.closed_at)}"})
    markers.sort(key=lambda m: m["t"] or "")
    return {"type": "chart_series", "unit": episode.currency, "currency": episode.currency, "points": _thin(points), "markers": markers,
            "source": "live snapshots (mark P&L)", "points_total": len(points)}


def _numbers_section(episode, story, metrics, snapshots, alert_groups, news):
    blocks = [_stat_strip(episode, story, metrics)]
    if any(s.mark_pnl is not None for s in snapshots):
        blocks.append(_chart(episode, snapshots, alert_groups, news, story))
    else:
        blocks.append(text("No live P&L path was recorded for this trade, so there is no chart."))
    return section("numbers", "Key numbers", blocks, "primary")


def _news_section(news):
    if not news:
        return section("news", "News that mattered", [text("No relevant news was stored for this trade's window.")], "primary")
    return section("news", "News that mattered", [
        {"type": "news_impact", "items": news},
        text("Shows what the market and the trade did during or after each item. That is timing, not proof of cause.")], "primary")


def _legs_section(episode, pack):
    order_types = {}
    for fill in (pack.get("execution") or {}).get("fills", []) or []:
        order_types.setdefault(fill.get("symbol"), fill.get("order_type") or "")
    rows = []
    for leg in episode.legs.all().order_by("pk"):
        contract = " ".join(x for x in (leg.symbol, f"{leg.right} {Decimal(leg.strike).normalize():f}" if leg.strike is not None else "",
                                       f"exp {leg.expiration.isoformat()}" if leg.expiration else "") if x)
        rows.append([contract, leg.role or "", leg.entry_side, order_types.get(leg.symbol) or "",
                     f"{Decimal(leg.entry_quantity).normalize():f} @ {Decimal(leg.entry_avg_price).normalize():f}",
                     f"{Decimal(leg.exit_quantity).normalize():f} @ {Decimal(leg.exit_avg_price).normalize():f}" if leg.exit_quantity else "not exited",
                     "" if leg.entry_slippage_bps is None else f"{Decimal(leg.entry_slippage_bps).normalize():f}",
                     "" if leg.exit_slippage_bps is None else f"{Decimal(leg.exit_slippage_bps).normalize():f}",
                     _money(leg.realized_pnl, episode.currency), _money(leg.commission, episode.currency)])
    blocks = [table(["Contract", "Role", "Side", "Order", "Entry (qty @ avg)", "Exit (qty @ avg)", "Entry slippage (bps)",
                     "Exit slippage (bps)", "Realised P&L", "Commission"], rows)] if rows else [text("No legs were recorded.")]
    return section("legs", "Legs and fills", blocks, "technical")


def _metrics_section(episode, metrics):
    cur = episode.currency
    flags = sorted(episode.data_quality_flags or [])
    header = kv([
        ("Instrument", episode.instrument_symbol), ("Strategy", f"{episode.instance_name} ({episode.strategy_key} v{episode.strategy_version})"),
        ("Mode", episode.execution_mode), ("Direction", episode.direction.replace("_", " ")),
        ("Status", episode.status), ("Opened", f"{explain_module.ist(episode.opened_at)} IST"),
        ("Closed", f"{explain_module.ist(episode.closed_at)} IST" if episode.closed_at else "still open"),
        ("Gross P&L", _money(episode.gross_pnl, cur)), ("Costs", _money(episode.commissions, cur)),
        ("Net P&L", _money(episode.net_pnl, cur) + (" (realised so far)" if episode.status == "OPEN" else "")
         + (" (estimated at expiry)" if episode.pnl_basis != "FILLS" else "")),
        ("Exit", (episode.exit_reason or "") + (f" / {episode.exit_subtype}" if episode.exit_subtype else "")),
        ("Data-quality flags", ", ".join(flags))])
    rows = [[k, str(v)] for k, v in sorted(metrics.items()) if k != "flags" and not isinstance(v, (dict, list))]
    blocks = [text("Trade facts"), header, text("All metrics (technical, deterministic)"),
              table(["Metric", "Value"], rows) if rows else text("No metrics were computed for this trade yet.")]
    return section("metrics", "All metrics (technical)", blocks, "technical")


def _why_section(review):
    why = []
    if review is None:
        why.append(text("No review has been written for this trade yet."))
    else:
        label = "Rule-based review only (the language model was not available)" if review.is_fallback else \
            f"Written by {review.model} using prompt {review.prompt_version}; confidence {review.confidence}; based on n = {review.sample_n} closed trade(s)"
        why.append(text(label))
        why.append(text(review.verdict))
        why.append(text(review.summary))
        note = (explain_module.latest_explain(review) or {}).get("analyst_note")
        if note:
            why.append(text(f"Analyst note: {note}"))
        if not review.is_fallback and review.sample_n < 8:
            why.append(text("Insufficient evidence for conclusions about the settings: the sample is small and the outcome is mostly noise."))
        why.append(kv([("Process grade", review.process_grade or "not graded"), ("Outcome class", review.outcome_class)]))
    return section("why", "AI review: decision quality (cited and checked)", why, "secondary")


def _predicted_section(episode, metrics):
    cur = episode.currency
    rows = []
    for label, predicted, actual in (
            ("Probability of profit", metrics.get("opt.pop"), "won" if episode.net_pnl > 0 else "lost" if episode.status != "OPEN" else "open"),
            ("Expected net P&L", metrics.get("opt.net_ev"), _money(episode.net_pnl, cur)),
            ("Breach probability up / down", f"{metrics.get('opt.breach_up')} / {metrics.get('opt.breach_down')}" if metrics.get("opt.breach_up") is not None else None, "see timeline"),
            ("Credit captured", None, metrics.get("opt.credit_capture")),
            ("Share of max profit realised", None, metrics.get("opt.realized_fraction_of_max_profit"))):
        if predicted is not None or actual not in (None, ""):
            rows.append([label, "" if predicted is None else str(predicted), "" if actual in (None, "") else str(actual)])
    return section("predicted-vs-actual", "Predicted vs actual", [
        table(["Measure", "Predicted at entry", "Actual"], rows),
        text("One trade cannot show whether a probability was well calibrated; calibration needs many trades.")], "secondary")


def build_report(episode, now=None):
    """Return {"episode_id", "title", "report_version", "provenance", "sections": [...]} for a closed or open episode.

    Order (contract §4): summary, numbers, news (primary); the review sections (secondary); then the folded technical
    sections entry_checks, legs, timeline, context, inputs, selection, metrics, provenance. Open trades get a "so far"
    story from their live snapshots (no evidence pack is needed)."""
    snapshot = getattr(episode, "evidence_snapshot", None)
    pack = snapshot.pack if snapshot else {}
    metrics = getattr(getattr(episode, "metrics_row", None), "metrics", {}) or {}
    snapshots = list(EpisodeLiveSnapshot.objects.filter(episode=episode).order_by("observed_at"))
    alerts = list(LiveAlert.objects.filter(episode=episode).order_by("first_seen"))
    alert_groups = _alert_groups(alerts)
    review = (TradeReview.objects.filter(episode=episode, scope="TRADE").order_by("-created_at").prefetch_related("mistakes", "suggestions").first())
    story = explain_module.safe_story(episode, now=now)
    news = [_sanitized(i) for i in explain_module.episode_news(episode, story, now=now)]
    explain = _explain_for(episode, review, story)
    sections = [_summary_section(episode, explain, story), _numbers_section(episode, story, metrics, snapshots, alert_groups, news),
                _news_section(news)]
    sections.append(_why_section(review))
    if episode.asset_family == "OPTION":
        sections.append(_predicted_section(episode, metrics))
    if review is not None:
        sections.append(section("mistakes", "Mistakes and findings", [table(
            ["Source", "Category", "Severity", "Finding"],
            [[m.source, m.category, m.severity, m.description] for m in review.mistakes.all().order_by("pk")])], "secondary"))
        if review.strengths:
            sections.append(section("strengths", "Strengths", [bullets(s["description"] for s in review.strengths)], "secondary"))
        sugg = [[s.pk, s.kind, s.parameter_key, f"{s.current_value} -> {s.proposed_value}" if s.kind == "PARAMETER" else "",
                 "HYPOTHESIS" if s.is_hypothesis else "defect-based", s.status, s.rationale,
                 f"POST /api/v1/intelligence/suggestions/{s.pk}/accept/ | /acknowledge/ | /reject/"] for s in review.suggestions.exclude(kind="EXPERIMENT").order_by("pk")]
        sections.append(section("suggestions", "Suggestions (proposals only; nothing is applied automatically)", [
            table(["Id", "Kind", "Parameter", "Change", "Evidence level", "Status", "Why", "Decide"], sugg) if sugg else text("No suggestions.")], "secondary"))
        playbook_section = _playbook_section(review)
        if playbook_section is not None:
            sections.append({**playbook_section, "importance": "secondary", "default_open": False})
    sections.append(section("learned", "What the system learned from this trade", _learned_blocks(episode, review), "secondary"))
    # ---- technical, folded --------------------------------------------------------------------------------
    entry = _parameters_section(episode, metrics, pack)
    gates = ((story or {}).get("decision") or {}).get("gates") or []
    entry_blocks = ([{"type": "gate_checks", "items": gates}] if gates else []) + entry["blocks"]
    sections.append(section("entry_checks", "Entry checks and settings used", entry_blocks, "technical"))
    sections.append(_legs_section(episode, pack))
    sections.append(section("timeline", "What happened (timeline, IST)", [_timeline(episode, pack, snapshots, alert_groups)], "technical"))
    operator = _operator_pack(episode, pack)
    context = _context_section(_context_pack(episode, pack), metrics)
    sections.append({**context, "importance": "technical", "default_open": False})
    inputs = _inputs_section(operator, bool(operator.get("selection")))
    sections.append({**inputs, "importance": "technical", "default_open": False})
    selection = _selection_section(operator)
    sections.append({**selection, "importance": "technical", "default_open": False})
    sections.append(_metrics_section(episode, metrics))
    sections.append(section("provenance", "Provenance", [kv([
        ("Report version", REPORT_VERSION),
        ("Metrics version", getattr(getattr(episode, "metrics_row", None), "metrics_version", None)),
        ("Evidence hash", snapshot.evidence_hash[:16] if snapshot else "not frozen yet (trade open)"),
        ("Story version", story.get("version")), ("Explanation source", explain.get("source")),
        ("Live snapshots", str(len(snapshots))), ("Alerts raised", str(len(alert_groups)))])], "technical"))
    return {"episode_id": episode.pk, "title": f"{episode.instrument_symbol} {episode.direction.replace('_', ' ').lower()} trade report",
            "report_version": REPORT_VERSION,
            "provenance": {
                "report_version": REPORT_VERSION, "episode_status": episode.status,
                "metrics_version": getattr(getattr(episode, "metrics_row", None), "metrics_version", None),
                "evidence_hash": snapshot.evidence_hash if snapshot else None,
                "pack_version": pack.get("pack_version"), "story_version": story.get("version"),
                "story_as_of": story.get("as_of"), "explain_source": explain.get("source"),
                "review_model": getattr(review, "model", None), "review_prompt_version": getattr(review, "prompt_version", None),
                "review_is_fallback": getattr(review, "is_fallback", None)},
            "sections": sections}


def _sanitized(item):
    from .evidence import sanitize_tree

    return sanitize_tree(item, 300)


# ---- Markdown ---------------------------------------------------------------------------------------------
def _fmt_value(item):
    value, unit = item.get("value"), item.get("unit")
    if value is None:
        return "n/a"
    if unit in ("INR", "USD") or item.get("currency"):
        return explain_module.signed_money(value, item.get("currency") or unit)
    if unit == "%":
        return f"{value:g}%"
    if unit == "days":
        return f"{value} days"
    return str(value)


DIRECTION_MARK = {"helped": "+", "hurt": "-", "neutral": "!", "data": "?"}


def block_lines(block):
    """Plain-text lines for one block (Markdown, also reused by the HTML and PDF renderers for new block types)."""
    kind = block["type"]
    if kind == "verdict":
        result = block.get("result") or {}
        lines = [f"**{explain_module.signed_money(result.get('value'), result.get('currency'))}"
                 f"{' so far' if block.get('so_far') else ''}** · Verdict: **{block.get('label') or 'n/a'}**"]
        if block.get("subtitle"):
            lines.append(block["subtitle"])
        if block.get("headline"):
            lines.append(f"> {block['headline']}")
        lines.append(f"_{'AI-written · checked' if block.get('source') == 'AI' else 'Auto-summary'}_")
        return lines
    if kind == "reasons":
        out = [f"**{block['title']}**"] if block.get("title") else []
        for item in block.get("items") or []:
            impact = f" ({explain_module.signed_money(item['impact'], item.get('currency'))}{', approximate' if item.get('confidence') == 'approx' else ''})" \
                if item.get("impact") is not None and item.get("currency") else ""
            out.append(f"- [{DIRECTION_MARK.get(item.get('direction'), '-')}] {item.get('text')}{impact}")
        return out
    if kind == "steps":
        out = [f"**{block['title']}**"] if block.get("title") else []
        return out + [f"{i}. {s}" for i, s in enumerate(block.get("items") or [], 1)]
    if kind == "stat_strip":
        return [" | ".join(f"{i['label']}: {_fmt_value(i)}" for i in block.get("items") or [])]
    if kind == "chart_series":
        points = block.get("points") or []
        if not points:
            return ["P&L chart: no points."]
        lo, hi = min(p["v"] for p in points), max(p["v"] for p in points)
        cur = block.get("currency")
        lines = [f"P&L path: {len(points)} points from {explain_module.ist(points[0]['t'])} to {explain_module.ist(points[-1]['t'])} IST, "
                 f"range {explain_module.signed_money(lo, cur)} to {explain_module.signed_money(hi, cur)}."]
        lines += [f"- {m['kind']}: {explain_module.ist(m['t'])} {m.get('label') or ''}".rstrip() for m in block.get("markers") or []
                  if m["kind"] in ("entry", "peak", "worst", "exit")]
        return lines
    if kind == "news_impact":
        out = []
        for item in block.get("items") or []:
            out.append(f"- {explain_module.ist(item.get('published_at'))} {item.get('title') or ''}: {item.get('plain') or ''}".strip())
        return out or ["No news."]
    if kind == "gate_checks":
        out = []
        for gate in block.get("items") or []:
            status = "passed" if gate.get("passed") else "FAILED"
            enforced = "" if gate.get("enforced", True) else " (not enforced by the engine)"
            margin = f", margin {gate['margin']:+g}" if isinstance(gate.get("margin"), (int, float)) else ""
            out.append(f"- {gate.get('name')}: {gate.get('value')} vs {gate.get('threshold')}{margin}: {status}{enforced}."
                       + (f" {gate['plain']}" if gate.get("plain") else ""))
        return out
    return []


def to_markdown(report):
    lines = [f"# {report['title']}", ""]
    appendix = False
    for sec in report["sections"]:
        if sec.get("importance") == "technical" and not appendix:
            lines += ["---", "", "# Appendix: technical details", ""]
            appendix = True
        lines += [f"## {sec['title']}", ""]
        for block in sec["blocks"]:
            kind = block["type"]
            if kind == "kv":
                lines += [f"- **{r['label']}:** {r['value']}" for r in block["rows"]]
            elif kind == "text":
                lines.append(block["text"])
            elif kind == "list":
                lines += [f"- {item}" for item in block["items"]]
            elif kind == "table":
                if block["rows"]:
                    lines.append("| " + " | ".join(block["columns"]) + " |")
                    lines.append("|" + "|".join("---" for _ in block["columns"]) + "|")
                    lines += ["| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in row) + " |" for row in block["rows"]]
                else:
                    lines.append("_None._")
            else:
                lines += block_lines(block)
            lines.append("")
    return "\n".join(lines).strip() + "\n"
