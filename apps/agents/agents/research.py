"""Research agent: runs the experiments a person would otherwise have to start and read. It never trades.

What it handles (phase 4):
- A backtest request (from the Strategy Manager: "test this parameter suggestion"): four backtests by playbook, the
  strategy as it is and with the change, each over an in-sample window and a later out-of-sample window (the last
  `out_of_sample_days` before yesterday). Same charges and rules as the Backtest tab.
- When all four are done, code compares them and sends the verdict to the Strategy Manager. PASSED needs, in BOTH
  windows: at least `min_trades` trades with the change, a higher net result than without it, and a max drawdown no
  more than a quarter worse. Anything else is REJECTED (or FAILED_TO_RUN). The verdict is code, never the model.
- Other questions sent to it: the model, with the backtest tools.
"""
from collections import defaultdict
from datetime import timedelta


from apps.agents import bus, conf
from apps.agents.base import BaseAgent, Situation

VARIANTS = ("BASE", "CHANGED")
WINDOWS = ("IN_SAMPLE", "OUT_OF_SAMPLE")


def study_tag(suggestion_id, variant, window):
    return f"study:{suggestion_id}:{variant}:{window}"


def compare(base, changed, min_trades):
    """One window: (passed, reasons). base/changed are backtest summaries."""
    reasons = []
    trades = changed.get("trades") or 0
    if trades < min_trades:
        reasons.append(f"only {trades} trades with the change (need {min_trades})")
    b_net, c_net = float(base.get("net_pnl") or 0), float(changed.get("net_pnl") or 0)
    if c_net <= b_net:
        reasons.append(f"net {c_net:,.0f} with the change vs {b_net:,.0f} without")
    b_dd, c_dd = float(base.get("max_drawdown_pct") or 0), float(changed.get("max_drawdown_pct") or 0)
    if abs(c_dd) > abs(b_dd) * 1.25 + 0.5:
        reasons.append(f"max drawdown {c_dd:.1f}% with the change vs {b_dd:.1f}% without")
    return not reasons, reasons


def verdict(runs, min_trades):
    """runs: {(variant, window): BacktestRun}. Returns (verdict, detail)."""
    if any(run.status == "FAILED" for run in runs.values()):
        return "FAILED_TO_RUN", {"errors": [run.error[:200] for run in runs.values() if run.status == "FAILED"]}
    detail, passed = {}, True
    for window in WINDOWS:
        base, changed = runs[("BASE", window)].summary or {}, runs[("CHANGED", window)].summary or {}
        ok, reasons = compare(base, changed, min_trades)
        detail[window.lower()] = {"passed": ok, "reasons": reasons,
                                  "base": {k: base.get(k) for k in ("trades", "net_pnl", "win_rate", "max_drawdown_pct")},
                                  "changed": {k: changed.get(k) for k in ("trades", "net_pnl", "win_rate", "max_drawdown_pct")}}
        passed = passed and ok
    return ("PASSED" if passed else "REJECTED"), detail


def _report(suggestion_id, instance_id, result, detail):
    def handle(run):
        from apps.agents.runtime import remember

        windows = "; ".join(f"{w.replace('_', '-')}: {'pass' if d['passed'] else 'fail'}"
                            + (f" ({', '.join(d['reasons'])})" if d.get("reasons") else "")
                            for w, d in detail.items() if isinstance(d, dict) and "passed" in d)
        text = f"Suggestion #{suggestion_id}: {result}. {windows}".strip()[:500]
        bus.send("research", "strategy_manager", "research_result", text=text,
                 body={"suggestion_id": suggestion_id, "strategy_instance_id": instance_id, "verdict": result,
                       "detail": detail}, correlation_id=f"strategy:{instance_id}")
        remember("research", f"study_done:{suggestion_id}", result)
        return {"verdict": result}
    return handle


class ResearchAgent(BaseAgent):
    name = "research"
    title = "Research agent"
    role = """You run backtests; you never trade. Requests to test a parameter suggestion are handled by code (four
backtests, verdict by fixed rules). You are asked other research questions: use run_backtest and get_backtest, judge
only by out-of-sample results with enough trades, and send what you found to the agent that asked (send_message).
Backtests overfit: never call a result good on in-sample numbers alone."""

    def has_work(self, now, phase):
        from apps.agents.models import AgentAction

        return AgentAction.objects.filter(agent=self.name, tool="run_backtest", status__in=["EXECUTED", "VERIFIED"],
                                          created_at__gte=now - timedelta(days=7)).exists()

    def detect(self, ctx):
        return self._finished_studies(ctx)

    def from_messages(self, ctx):
        requests = [m for m in ctx.inbox if m.topic == "backtest_request" and (m.body or {}).get("strategy_instance_id")]
        rest = [m for m in ctx.inbox if m not in requests]
        out = [self._start_study(m) for m in requests]
        others = type(ctx)(now=ctx.now, phase=ctx.phase, inbox=rest, mode=ctx.mode, run=ctx.run, state=ctx.state)
        return out + super().from_messages(others)

    def _start_study(self, message):
        body = message.body or {}
        sid = body.get("suggestion_id") or f"m{message.pk}"
        instance_id = body["strategy_instance_id"]
        overrides = body.get("parameter_overrides") or {}
        playbook = [("run_backtest", {"strategy_instance_id": instance_id, "window": window,
                                      "parameter_overrides": overrides if variant == "CHANGED" else {},
                                      "tag": study_tag(sid, variant, window)},
                     f"study for suggestion #{sid}: {variant.lower()} strategy, {window.lower().replace('_', '-')}")
                    for variant in VARIANTS for window in WINDOWS]
        return Situation(key=f"msg:{message.pk}", kind="study_started", severity="LOW", from_message=True,
                         title=f"Backtest study for suggestion #{sid}", facts={"request": body},
                         strategy_instance_id=instance_id, target_key=f"strategy:{instance_id}", playbook=playbook)

    def _finished_studies(self, ctx):
        from apps.agents.models import AgentAction
        from apps.agents.runtime import recall
        from apps.backtest.models import BacktestRun

        studies = defaultdict(dict)
        rows = AgentAction.objects.filter(agent=self.name, tool="run_backtest", status__in=["EXECUTED", "VERIFIED"],
                                          created_at__gte=ctx.now - timedelta(days=7)).order_by("created_at")
        for action in rows:
            tag = str(action.arguments.get("tag") or "")
            parts = tag.split(":")
            if len(parts) != 4 or parts[0] != "study":
                continue
            run_id = ((action.result or {}).get("data") or {}).get("backtest_run_id")
            studies[(parts[1], action.arguments["strategy_instance_id"])][(parts[2], parts[3])] = run_id
        out = []
        min_trades = conf.threshold(self.name, "min_trades")
        for (sid, instance_id), run_ids in studies.items():
            if len(run_ids) < 4 or recall(self.name, f"study_done:{sid}"):
                continue
            runs = {k: BacktestRun.objects.filter(pk=v).first() for k, v in run_ids.items()}
            if any(r is None for r in runs.values()):
                continue
            if any(r.status in {"QUEUED", "RUNNING"} for r in runs.values()):
                continue
            result, detail = verdict(runs, min_trades)
            out.append(Situation(
                key=f"study:{sid}", kind="study_finished", severity="LOW",
                title=f"Backtest study for suggestion #{sid}: {result}", facts={"verdict": result,
                                                                                "runs": sorted(run_ids.values())},
                strategy_instance_id=instance_id, target_key=f"strategy:{instance_id}",
                handler=_report(int(sid) if str(sid).isdigit() else sid, instance_id, result, detail)))
        return out

