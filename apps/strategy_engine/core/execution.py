"""Execution engine and position manager (reference section 16), wired to the terminal's gateway.

Ported behaviour: modes DISABLED / PAPER / LIVE with every LIVE gate, entry gates, one entry per cycle, idempotent
order refs, duplicate refusal, re-quote of every leg (<= 15 s, spread <= 5%), refusal of a worse price, IBKR what-if
margin (<= available funds, <= 40% of NLV), one combo LIMIT order at the natural price, UNCERTAIN handling,
reconciliation (fills, partials, rejections, cancels, 60 s timeout, NOT_SUBMITTED), automatic exits, cancel-all,
emergency flatten.

Changes (QUANT_CHANGES.md):
  Q10  rebalance (equity) trades are marked COMPLETED on fill instead of becoming positions that block R3 forever.
  Q13  exits of engine positions continue while the mode is DISABLED, in the mode the position was opened in;
       only the separate, confirmed "pause exits" control stops them, and a red alert is raised for every exit due.
  Q15  a due time exit without fresh quotes raises a red alert on every tick; nothing is auto-flattened.
  Q16  exit orders use the live engine's order policy (MKT); entries stay natural-price LIMIT orders.
  Q17  futures / any P&L = price difference x contracts actually filled x multiplier.
  Q18  a partially filled exit splits the position: the filled part is CLOSED with P&L on the filled quantity only,
       the remainder stays OPEN and managed.
  B3   fills are stored before order statuses are processed, and a later commission report updates the fill; realised
       P&L of positions closed today is re-booked when commissions change.
  B4   an order IBKR no longer reports (restart, completed elsewhere) is resolved from completed orders / executions
       after 3x the timeout instead of staying SUBMITTED forever.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from datetime import date, datetime
from typing import Optional

from .calendar import _hhmm, now_ist
from .config import Config
from .data_hub import MarketState
from .models import OrderSpec, jsonable
from .strategies import STRATEGY_BY_ID, EvalContext
from .strategies.options import natural_net

OPEN_ORDER_STATES = ("SUBMITTING", "SUBMITTED", "PARTIAL", "UNCERTAIN", "CANCEL_REQUESTED")
ACTIVE_ORDER_STATES = ("SUBMITTED", "PARTIAL", "UNCERTAIN", "CANCEL_REQUESTED")


def _json(x):
    return json.loads(x) if isinstance(x, str) and x else (x or {})


def _date(x):
    return x if isinstance(x, date) else date.fromisoformat(str(x)[:10])


class ExecutionEngine:
    def __init__(self, engine):
        self.e = engine
        self._lock = threading.RLock()

    @property
    def store(self):
        return self.e.store

    # ------------------------------------------------------------------ mode and gates
    def requested_mode(self) -> str:
        return (os.environ.get("FINFLOCK_EXECUTION_MODE") or self.store.get_setting("execution_mode", "DISABLED")).upper()

    def mode(self) -> tuple:
        """-> (effective mode, [reasons it is lower than requested])."""
        want = self.requested_mode()
        if want not in ("DISABLED", "PAPER", "LIVE"):
            return "DISABLED", [f"Unknown execution mode {want}"]
        if want == "DISABLED":
            return "DISABLED", []
        st = self._status()
        problems = []
        if not st.get("connected"):
            problems.append("IBKR not connected")
        if st.get("readonly"):
            problems.append("The IBKR gateway session does not accept orders (commands disabled / read-only)")
        if want == "PAPER" and st.get("connected") and not (st.get("paper_account") and st.get("paper_session")):
            problems.append("PAPER mode requires a paper account (DU... on IBKR, FFP-... on Zerodha) on a paper gateway session")
        if want == "LIVE":
            if os.environ.get("FINFLOCK_ALLOW_LIVE") != "YES":
                problems.append("LIVE requires FINFLOCK_ALLOW_LIVE=YES")
            if not self.store.get_setting("paper_lifecycle_verified"):
                problems.append("LIVE requires a recorded paper lifecycle verification (verify-paper command)")
            if st.get("paper_account"):
                problems.append("LIVE mode but the connected account is a paper account")
            if st.get("paper_session"):
                problems.append("LIVE mode but the gateway session is a paper session")
        return ("DISABLED", problems) if problems else (want, [])

    def _status(self) -> dict:
        try:
            return self.e.gw.status() if self.e.gw else {"connected": False}
        except Exception as ex:
            return {"connected": False, "last_error": str(ex)}

    def can_send(self, pos_mode: Optional[str]) -> tuple:
        """Exits (Q13): allowed in the mode the position was opened in, whatever the requested entry mode is."""
        st = self._status()
        if not st.get("connected"):
            return False, "IBKR not connected"
        if st.get("readonly"):
            return False, "The gateway session does not accept orders"
        if pos_mode == "PAPER" and not st.get("paper_account"):
            return False, "Position opened in PAPER but the connected account is not a paper account"
        if pos_mode == "LIVE" and st.get("paper_account"):
            return False, "Position opened in LIVE but the connected account is a paper account"
        return True, ""

    def entry_gates(self, ms: MarketState, cfg: Config) -> list:
        g = []
        mode, why = self.mode()
        if mode == "DISABLED":
            g.append("Execution mode DISABLED" + (": " + "; ".join(why) if why else ""))
        if self.store.get_setting("kill_switch", False):
            g.append("Global kill switch ON")
        if not ms.connected:
            g.append("IBKR disconnected")
        if ms.market_data_type not in (None, 1):
            g.append("Market data not live")
        if ms.calendar and not ms.calendar.is_open(ms.as_of, cfg.value("market.session_open")):
            g.append("Market closed")
        if ms.as_of.time() > _hhmm(cfg.value("execution.entry_window_end")):
            g.append(f"After the {cfg.value('execution.entry_window_end')} entry cut-off")
        unc = self.store.orders(statuses=("UNCERTAIN",))
        if unc:
            g.append("Unreconciled order status: " + ", ".join(u["order_ref"] for u in unc))
        b = self.e.budget(ms, cfg)
        dp = self.e.day_pnl()
        if dp is None:
            g.append("Daily P&L unavailable (an open position has no mark)")
        elif b is not None and dp <= -cfg.value("capital.daily_loss_limit_pct_nlv") * b:
            g.append("Daily loss limit reached")
        return g

    # ------------------------------------------------------------------ helpers
    def _order_row(self, ref, strategy, cand, purpose, mode, status, legs, limit, qty, detail="", order_type="LMT"):
        t = now_ist()
        self.store.insert_order({"order_ref": ref, "ts": t, "strategy": strategy, "candidate_id": cand, "purpose": purpose,
                                 "mode": mode, "status": status, "limit_price": limit, "quantity": qty,
                                 "legs": json.dumps(jsonable(legs)), "detail": detail, "updated_at": t,
                                 "order_type": order_type})

    def _set_order(self, ref, **kw):
        kw["updated_at"] = now_ist()
        self.store.update_order(ref, **kw)

    def _fresh_legs(self, legs, cfg):
        """Re-read quotes for every leg immediately before an order. -> (legs with fresh bid/ask, [problems])"""
        gw, probs, out = self.e.gw, [], []
        opt = [l for l in legs if l.get("sec_type") == "OPT"]
        fut = [l for l in legs if l.get("sec_type") == "FUT"]
        stk = [l for l in legs if l.get("sec_type") == "STK"]
        if opt:
            exps = sorted({_date(l["expiry"]) for l in opt})
            ks = sorted({float(l["strike"]) for l in opt})
            qi = {(q.expiry, q.right, q.strike): q for q in gw.option_quotes(exps, ks)}
            for l in opt:
                q = qi.get((_date(l["expiry"]), l["right"], float(l["strike"])))
                if q is None:
                    probs.append(f"No quote for {l['strike']}{l['right']} {_date(l['expiry'])}")
                    continue
                out.append({**l, "bid": q.bid, "ask": q.ask, "quote_ts": q.quote_ts, "con_id": q.con_id or l.get("con_id")})
        if fut:
            f = gw.future_front()
            for l in fut:
                if str(f.get("con_id")) != str(l.get("con_id")):
                    probs.append("Held future is not the current front month; it cannot be re-quoted as the front month")
                    continue
                out.append({**l, "bid": f["bid"], "ask": f["ask"], "quote_ts": f["ts"]})
        if stk:
            qs = gw.stock_quotes([l["symbol"] for l in stk])
            for l in stk:
                q = qs.get(l["symbol"], {})
                out.append({**l, "bid": q.get("bid"), "ask": q.get("ask"), "quote_ts": q.get("ts")})
        mx, sp = cfg.value("execution.max_quote_age_at_submit_seconds"), cfg.value("execution.max_spread_pct_at_submit")
        for l in out:
            if not (l["bid"] and l["ask"] and l["ask"] >= l["bid"]):
                probs.append(f"No two-sided quote for {l.get('strike') or l.get('symbol')}")
                continue
            age = (now_ist() - l["quote_ts"]).total_seconds() if l.get("quote_ts") else None
            if age is None or age > mx:
                probs.append(f"Quote for {l.get('strike') or l.get('symbol')} is {age if age is None else round(age)} s old (> {mx})")
            mid = (l["bid"] + l["ask"]) / 2
            if mid > 0 and (l["ask"] - l["bid"]) / mid > sp:
                probs.append(f"Spread {(l['ask'] - l['bid']) / mid:.1%} > {sp:.0%} on {l.get('strike') or l.get('symbol')}")
        if len(out) != len(legs):
            probs.append("Not every leg could be re-quoted")
        return out, probs

    @staticmethod
    def _spec(ref, legs, qty, net_per_unit, order_type="LMT"):
        """Combos: action BUY, limit = net debit (positive) or -credit (negative). Single legs: positive price.
        MKT orders carry no price."""
        if len(legs) == 1:
            l = legs[0]
            px = None if order_type == "MKT" else (l["ask"] if l["side"] == "BUY" else l["bid"])
            return OrderSpec(ref, legs, qty, px, action=l["side"], order_type=order_type)
        return OrderSpec(ref, legs, qty, None if order_type == "MKT" else round(-net_per_unit, 2), action="BUY",
                         order_type=order_type)

    # ------------------------------------------------------------------ entries
    def enter(self, run: dict, ms: MarketState, cfg: Config) -> list:
        mode, _ = self.mode()
        results = []
        if run["execution"]["entry_gates"] or mode == "DISABLED":
            return results
        queue_ = [o for sid, r in run["strategies"].items() for o in r["opportunities"] if o["stage"] == "EXECUTION_ELIGIBLE"]
        queue_.sort(key=lambda o: o.get("exec_rank", 99))
        for o in queue_[:cfg.value("execution.max_new_entries_per_cycle")]:
            results.append(self.submit_entry(o, run, ms, cfg, mode))
        return results

    def _multiplier(self, o, ms):
        if o["instrument"] == "OPTIONS":
            return float((ms.chain or {}).get("multiplier") or 0) or None
        if o["instrument"] == "FUTURES":
            return float((ms.future or {}).get("multiplier") or 0) or None
        return 1.0

    def submit_entry(self, o: dict, run: dict, ms: MarketState, cfg: Config, mode: str) -> dict:
        with self._lock:
            sid = o["strategy"]
            legs_key = "|".join(f"{l.get('con_id')}:{l['side']}" for l in o["legs"])
            ref = "FF-" + sid[:10] + "-" + now_ist().strftime("%Y%m%d") + "-" + hashlib.sha256(legs_key.encode()).hexdigest()[:10]
            if self.store.order(ref):
                return self._skip(run, o, "DUPLICATE", f"Order {ref} already exists today")
            try:
                ibkr_open = self.e.gw.open_orders()
            except Exception as ex:
                return self._skip(run, o, "BROKER_STATE_UNKNOWN", f"Cannot read IBKR open orders: {ex}")
            if any(x.get("order_ref") == ref for x in ibkr_open) or \
                    any(str(x.get("order_ref") or "").startswith("FF-" + sid[:10]) for x in ibkr_open):
                return self._skip(run, o, "DUPLICATE", "An order for this strategy is already working at IBKR")
            if any(p["strategy"] == sid for p in self.e.open_positions()):
                return self._skip(run, o, "INSTANCE_NOT_FLAT", "Strategy already has an open or pending position")
            mult = self._multiplier(o, ms)
            if not mult:
                return self._skip(run, o, "MULTIPLIER_UNKNOWN", "IBKR contract multiplier unavailable")
            try:
                legs, probs = self._fresh_legs(o["legs"], cfg)
            except Exception as ex:
                return self._skip(run, o, "QUOTE_REFRESH_FAILED", str(ex))
            if probs:
                return self._skip(run, o, "PRE_TRADE_DATA", "; ".join(probs))
            if o["instrument"] == "OPTIONS":
                net = natural_net(legs)
                if net is None or o["entry_net"] is None or net < o["entry_net"] - 1e-9:
                    return self._skip(run, o, "PRICE_MOVED", f"Executable net {net} is worse than the evaluated {o['entry_net']}; re-evaluate next cycle")
            else:
                net = None
            spec = self._spec(ref, legs, o["quantity"], net if net is not None else 0)
            try:
                wi = self.e.gw.what_if(spec)
                acct = self.e.gw.account()
            except Exception as ex:
                return self._skip(run, o, "WHAT_IF_FAILED", str(ex))
            nlv, avail, im = acct.get("NetLiquidation"), acct.get("AvailableFunds"), acct.get("InitMarginReq") or 0
            chg = wi.get("init_margin_change")
            if chg is None or avail is None or nlv is None:
                return self._skip(run, o, "MARGIN_UNKNOWN", "IBKR what-if did not return a margin change; not submitting")
            if chg > avail or (im + chg) > cfg.value("capital.margin_use_max_pct_nlv") * nlv:
                return self._skip(run, o, "MARGIN", f"Margin change {chg:,.0f}: available {avail:,.0f}, cap {cfg.value('capital.margin_use_max_pct_nlv'):.0%} of NLV")
            self._order_row(ref, sid, o["candidate_id"], "ENTRY", mode, "SUBMITTING", legs, spec.limit_price, spec.quantity)
            pos_id = "POS-" + uuid.uuid4().hex[:10].upper()
            atr14 = (o.get("metrics") or {}).get("atr") or (run.get("regime") or {}).get("atr14")
            self.store.insert_position({
                "position_id": pos_id, "strategy": sid, "opened_at": now_ist(), "status": "PENDING_ENTRY",
                "entry_order_ref": ref, "legs": json.dumps(jsonable(legs)),
                "entry_net": net if net is not None else o["entry_net"], "quantity": spec.quantity,
                "exit_plan": json.dumps(jsonable(o["exit_plan"])), "max_loss": o["max_loss"], "mode": mode,
                "multiplier": mult,
                "detail": json.dumps(jsonable({"direction": o.get("direction"), "candidate": o["candidate_id"], "lots": o["lots"],
                                               "instrument": o["instrument"], "run_id": run["run_id"], "mode": mode,
                                               "source_strategy": o.get("source_strategy"), "multiplier": mult,
                                               "lot_units": run.get("lot_size"), "order_lot": run.get("order_lot"),
                                               "atr14_entry": atr14, "evaluated_net": o["entry_net"],
                                               "regime_at_entry": (run.get("regime") or {}).get("confirmed")}))})
            try:
                res = self.e.gw.place(spec)
                self._set_order(ref, status="SUBMITTED", ib_order_id=res.get("order_id"), perm_id=res.get("perm_id"),
                                detail=f"IBKR status {res.get('status')}")
                self.store.log_decision(run["run_id"], sid, o["candidate_id"], "EXECUTION", "SUBMITTED",
                                        f"{mode} order {ref} limit {spec.limit_price} x {spec.quantity}", {"what_if": wi})
                return {"order_ref": ref, "status": "SUBMITTED"}
            except Exception as ex:
                self._set_order(ref, status="UNCERTAIN", detail=f"Submission raised {type(ex).__name__}: {ex}; reconcile before any retry")
                self.store.log_decision(run["run_id"], sid, o["candidate_id"], "EXECUTION", "UNCERTAIN", str(ex))
                return {"order_ref": ref, "status": "UNCERTAIN"}

    def _skip(self, run, o, code, reason):
        self.store.log_decision(run["run_id"], o["strategy"], o["candidate_id"], "EXECUTION", "SKIPPED", f"{code}: {reason}")
        return {"candidate_id": o["candidate_id"], "status": "SKIPPED", "code": code, "reason": reason}

    # ------------------------------------------------------------------ reconciliation
    def reconcile(self, cfg: Config) -> list:
        out = []
        with self._lock:
            # B3: executions first, so a fill processed below already has its commission row.
            try:
                for f in self.e.gw.executions():
                    self.store.upsert_fill(f)
            except Exception as ex:
                out.append({"executions": f"unavailable: {ex}"})
            for od in self.store.orders(statuses=ACTIVE_ORDER_STATES, limit=None):
                try:
                    st = self.e.gw.order_status(od["order_ref"])
                except Exception as ex:
                    out.append({"order_ref": od["order_ref"], "error": str(ex)})
                    continue
                age = (now_ist() - od["ts"]).total_seconds()
                if st is None:
                    if age > 3 * cfg.value("execution.order_timeout_seconds"):
                        fills = self.store.fills(order_refs=[od["order_ref"]])
                        if fills:
                            self._set_order(od["order_ref"], status="UNCERTAIN",
                                            detail="IBKR reports executions but no order status; check TWS and reconcile")
                            self.store.raise_alert(f"order:{od['order_ref']}", "RED",
                                                   f"Order {od['order_ref']} has executions but no IBKR status")
                        else:
                            self._set_order(od["order_ref"], status="NOT_SUBMITTED",
                                            detail="Not found at IBKR (open, completed orders and executions) after the timeout")
                            self._discard_pending(od)
                    continue
                s = st["status"]
                self._set_order(od["order_ref"], ib_order_id=st.get("order_id"), perm_id=st.get("perm_id"), filled=st["filled"],
                                avg_fill_price=st["avg_fill_price"])
                if s == "Filled":
                    self._set_order(od["order_ref"], status="FILLED")
                    self._on_fill(od, st)
                elif s in ("Cancelled", "ApiCancelled", "Inactive"):
                    self._set_order(od["order_ref"], status="CANCELLED" if s != "Inactive" else "REJECTED",
                                    detail="; ".join(st.get("log") or []))
                    if st["filled"] > 0:
                        self._on_fill(od, st, partial=True)
                    else:
                        self._discard_pending(od)
                else:
                    if st["filled"] > 0:
                        self._set_order(od["order_ref"], status="PARTIAL")
                    if age > cfg.value("execution.order_timeout_seconds") and od["status"] != "CANCEL_REQUESTED":
                        try:
                            self.e.gw.cancel(od["order_ref"])
                            self._set_order(od["order_ref"], status="CANCEL_REQUESTED", detail="Timeout: cancelling unfilled remainder")
                        except Exception as ex:
                            out.append({"order_ref": od["order_ref"], "error": f"cancel failed: {ex}"})
                out.append({"order_ref": od["order_ref"], "status": s, "filled": st["filled"]})
            self._rebook_today()
        return out

    def _discard_pending(self, od):
        if od["purpose"] == "ENTRY":
            p = self.store.position_by_order(od["order_ref"], "ENTRY")
            if p and p["status"] == "PENDING_ENTRY":
                self.store.update_position(p["position_id"], status="DISCARDED", closed_at=now_ist())
        else:
            p = self.store.position_by_order(od["order_ref"], "EXIT")
            if p and p["status"] == "PENDING_EXIT":
                self.store.update_position(p["position_id"], status="OPEN", exit_order_ref=None)

    def _signed_unit(self, od, avg):
        """Fill price -> signed cash per unit (+ received, - paid)."""
        legs = _json(od["legs"])
        if len(legs) > 1:
            return -avg                                    # combo bought at a negative price = credit received
        return avg if legs[0]["side"] == "SELL" else -avg

    def _commission(self, refs) -> float:
        return sum(float(f.get("commission") or 0) for f in self.store.fills(order_refs=[r for r in refs if r], limit=None))

    def _leg_entry_prices(self, p, entry_ref, net):
        """Per-leg entry prices for the existing exit gate: IBKR executions per leg (by conid) when reported; otherwise
        the quoted leg prices at submission scaled so they sum to the actual fill net (flagged)."""
        legs = _json(p["legs"])
        by_con = {}
        for f in self.store.fills(order_refs=[entry_ref], limit=None):
            if f.get("con_id"):
                by_con.setdefault(str(f["con_id"]), []).append((float(f["quantity"] or 0), float(f["price"] or 0)))
        out, flag = [], None
        for l in legs:
            rows = by_con.get(str(l.get("con_id")))
            if rows and sum(q for q, _ in rows) > 0:
                out.append(sum(q * px for q, px in rows) / sum(q for q, _ in rows))
            else:
                out.append(None)
        if any(x is None for x in out):
            quoted = [(l["bid"] if l["side"] == "SELL" else l["ask"]) for l in legs]
            q_net = sum(px if l["side"] == "SELL" else -px for l, px in zip(legs, quoted))
            scale = (net / q_net) if q_net else 1.0
            out = [px * scale for px in quoted]
            flag = "LEG_PRICES_ALLOCATED_FROM_COMBO_FILL"
        return out, flag

    def _on_fill(self, od, st, partial=False):
        cash = self._signed_unit(od, st["avg_fill_price"])
        filled = float(st["filled"])
        if od["purpose"] == "ENTRY":
            p = self.store.position_by_order(od["order_ref"], "ENTRY")
            if not p:
                return
            d = _json(p["detail"])
            inst = d.get("instrument")
            entry = st["avg_fill_price"] if inst in ("FUTURES", "EQUITIES") else cash
            if inst == "EQUITIES":
                # Q10: a rebalance trade is complete when filled; it is not a position to manage or to block R3.
                self.store.update_position(p["position_id"], status="COMPLETED", entry_net=entry, quantity=filled,
                                           closed_at=now_ist())
                return
            fields = {"status": "OPEN", "entry_net": entry, "quantity": filled}
            if inst == "OPTIONS":
                prices, flag = self._leg_entry_prices(p, od["order_ref"], entry)
                legs = _json(p["legs"])
                for l, px in zip(legs, prices):
                    l["entry_price"] = px
                fields["legs"] = json.dumps(jsonable(legs))
                if flag:
                    d.setdefault("flags", []).append(flag)
            if partial:
                d.setdefault("flags", []).append("PARTIAL_ENTRY_FILL")
                if p.get("max_loss") and p.get("quantity"):
                    fields["max_loss"] = p["max_loss"] * filled / float(p["quantity"])
            fields["detail"] = json.dumps(jsonable(d))
            self.store.update_position(p["position_id"], **fields)
            return
        p = self.store.position_by_order(od["order_ref"], "EXIT")
        if not p:
            return
        d = _json(p["detail"])
        total = float(p["quantity"])
        mult = float(p.get("multiplier") or d.get("multiplier") or 0)
        if not mult:
            self.store.raise_alert(f"pnl:{p['position_id']}", "RED", f"{p['position_id']}: multiplier unknown, P&L not booked")
            mult = None
        gross = None
        if mult:
            if d.get("instrument") == "FUTURES":
                lg = _json(p["legs"])[0]
                sign = 1 if lg["side"] == "BUY" else -1
                gross = (st["avg_fill_price"] - p["entry_net"]) * sign * filled * mult        # Q17
            else:
                gross = (p["entry_net"] + cash) * filled * mult
        share = filled / total if total else 1.0
        comm = self._commission([p["entry_order_ref"]]) * share + self._commission([od["order_ref"]])
        pnl = None if gross is None else gross - comm
        now = now_ist()
        if filled < total - 1e-9:
            # Q18: book the filled part only; the remainder stays OPEN and keeps being managed.
            child = dict(p)
            child.update({"position_id": p["position_id"] + "-P" + uuid.uuid4().hex[:4].upper(), "status": "CLOSED",
                          "quantity": filled, "closed_at": now, "realised_pnl": pnl, "gross_pnl": gross,
                          "max_loss": None if p.get("max_loss") is None else p["max_loss"] * share,
                          "parent_id": p["position_id"], "exit_order_ref": od["order_ref"]})
            self.store.insert_position(child)
            self.store.update_position(p["position_id"], status="OPEN", exit_order_ref=None, quantity=total - filled,
                                       max_loss=None if p.get("max_loss") is None else p["max_loss"] * (1 - share))
            return
        self.store.update_position(p["position_id"], status="CLOSED", closed_at=now, realised_pnl=pnl, gross_pnl=gross)

    def _rebook_today(self):
        """B3: commissions often arrive after the fill; re-book today's closed positions with the stored commissions."""
        today = now_ist().date()
        for p in self.store.positions(statuses=("CLOSED",)):
            if p.get("gross_pnl") is None or not p.get("closed_at") or p["closed_at"].date() != today:
                continue
            total_qty = float(p["quantity"] or 0)
            parent = self.store.position(p["parent_id"]) if p.get("parent_id") else None
            entry_qty = total_qty + (float(parent["quantity"] or 0) if parent and parent["status"] == "OPEN" else 0)
            share = total_qty / entry_qty if entry_qty else 1.0
            comm = self._commission([p["entry_order_ref"]]) * share + self._commission([p.get("exit_order_ref")])
            pnl = p["gross_pnl"] - comm
            if p.get("realised_pnl") is None or abs(pnl - p["realised_pnl"]) > 1e-6:
                self.store.update_position(p["position_id"], realised_pnl=pnl)

    # ------------------------------------------------------------------ marks and exits
    def marks_for(self, pos, cfg) -> dict:
        legs = _json(pos["legs"])
        fresh_legs, probs = self._fresh_legs(legs, cfg)
        mult = float(pos.get("multiplier") or 0)
        qty = float(pos.get("quantity") or 0)
        base = {"lot": mult * qty if mult else None, "legs": fresh_legs, "problems": probs, "quantity": qty, "multiplier": mult}
        if probs or len(fresh_legs) != len(legs):
            return {**base, "fresh": False}
        close_cost = sum(l["ask"] if l["side"] == "SELL" else -l["bid"] for l in fresh_legs)    # buy back shorts, sell longs
        close_value = sum(l["bid"] if l["side"] == "BUY" else -l["ask"] for l in fresh_legs)
        price = None
        unreal = None
        if fresh_legs and fresh_legs[0].get("sec_type") == "FUT":
            price = (fresh_legs[0]["bid"] + fresh_legs[0]["ask"]) / 2
            sign = 1 if fresh_legs[0]["side"] == "BUY" else -1
            unreal = (price - pos["entry_net"]) * sign * qty * mult if mult else None
        elif pos.get("entry_net") is not None and mult:
            unreal = (pos["entry_net"] - close_cost) * qty * mult
        return {**base, "fresh": True, "close_cost": close_cost, "close_value": close_value, "price": price,
                "unrealised_pnl": unreal, "mark_ts": now_ist()}

    def manage(self, ctx: EvalContext, force_rule: Optional[str] = None) -> list:
        out = []
        paused = bool(self.store.get_setting("pause_exits", False))
        for p in self.store.positions(statuses=("OPEN",)):
            strat = STRATEGY_BY_ID.get(p["strategy"])
            d = _json(p["detail"])
            try:
                marks = self.marks_for(p, ctx.cfg)
            except Exception as ex:
                self.store.raise_alert(f"mark:{p['position_id']}", "AMBER", f"{p['position_id']}: cannot mark ({ex})")
                out.append({"position_id": p["position_id"], "error": str(ex)})
                if not force_rule:
                    continue
                marks = {"fresh": False, "legs": _json(p["legs"]), "problems": [str(ex)]}
            if marks.get("fresh") and marks.get("unrealised_pnl") is not None:
                self.store.update_position(p["position_id"], unrealised_pnl=marks["unrealised_pnl"], mark_ts=marks["mark_ts"])
                self.store.clear_alert(f"mark:{p['position_id']}")
            if force_rule:
                decision = {"rule": force_rule, "reason": "Emergency flatten requested"}
            else:
                decision = strat.manage(p, ctx, marks)
            if not decision:
                self.store.clear_alert(f"exit:{p['position_id']}")
                continue
            if decision.get("hold"):
                if decision.get("alert"):
                    self.store.raise_alert(f"gate:{p['position_id']}", "AMBER", f"{p['position_id']}: {decision['reason']}")
                continue
            if decision.get("stale") and not force_rule:
                n = int(d.get("stale_exit_ticks", 0)) + 1
                d["stale_exit_ticks"] = n
                self.store.update_position(p["position_id"], detail=json.dumps(jsonable(d)))
                self.store.raise_alert(f"exit:{p['position_id']}", "RED",
                                       f"Time exit due, no fresh quotes ({p['strategy']} {p['position_id']}, {n} ticks): {decision['reason']}")
                self.store.log_decision(ctx.run_id, p["strategy"], p["position_id"], "MANAGEMENT", "EXIT_DUE_NO_QUOTES",
                                        decision["reason"])
                continue
            pos_mode = d.get("mode") or p.get("mode")
            if paused and not force_rule:
                self.store.raise_alert(f"exit:{p['position_id']}", "RED",
                                       f"Exit due but exits are paused: {p['strategy']} {decision['rule']}")
                self.store.log_decision(ctx.run_id, p["strategy"], p["position_id"], "MANAGEMENT", "EXIT_DUE_NOT_SENT",
                                        f"{decision['rule']}: {decision['reason']} (exits paused)")
                continue
            ok, why = self.can_send(pos_mode)
            if not ok:
                self.store.raise_alert(f"exit:{p['position_id']}", "RED", f"Exit due but not sent ({why}): {p['strategy']} {decision['rule']}")
                self.store.log_decision(ctx.run_id, p["strategy"], p["position_id"], "MANAGEMENT", "EXIT_DUE_NOT_SENT",
                                        f"{decision['rule']}: {decision['reason']} ({why})")
                continue
            out.append(self.submit_exit(p, marks, decision, ctx, pos_mode))
        return out

    def submit_exit(self, p, marks, decision, ctx, mode):
        with self._lock:
            n = self.store.count_orders_with_prefix(p["position_id"] + "-X")
            ref = f"{p['position_id']}-X{n + 1}"
            src_legs = marks.get("legs") if marks.get("fresh") else _json(p["legs"])
            legs = [{**l, "side": "BUY" if l["side"] == "SELL" else "SELL"} for l in src_legs]
            order_type = ctx.cfg.value("execution.exit_order_type")
            net = natural_net(legs) if marks.get("fresh") else None
            if order_type != "MKT" and net is None:
                self.store.raise_alert(f"exit:{p['position_id']}", "RED", f"{p['position_id']}: exit cannot be priced")
                return {"position_id": p["position_id"], "status": "NOT_SENT"}
            spec = self._spec(ref, legs, int(p["quantity"]), net if net is not None else 0, order_type=order_type)
            self._order_row(ref, p["strategy"], p["position_id"], "EXIT", mode, "SUBMITTING", legs, spec.limit_price, spec.quantity,
                            f"{decision['rule']}: {decision['reason']}", order_type=order_type)
            self.store.update_position(p["position_id"], status="PENDING_EXIT", exit_order_ref=ref,
                                       exit_rule=decision["rule"])
            try:
                res = self.e.gw.place(spec)
                self._set_order(ref, status="SUBMITTED", ib_order_id=res.get("order_id"), perm_id=res.get("perm_id"))
                self.store.clear_alert(f"exit:{p['position_id']}")
                self.store.log_decision(ctx.run_id, p["strategy"], p["position_id"], "MANAGEMENT", "EXIT_SUBMITTED",
                                        f"{decision['rule']}: {decision['reason']}; {order_type} order {ref}")
                return {"position_id": p["position_id"], "order_ref": ref, "rule": decision["rule"]}
            except Exception as ex:
                self._set_order(ref, status="UNCERTAIN", detail=str(ex))
                self.store.raise_alert(f"exit:{p['position_id']}", "RED", f"Exit order {ref} uncertain: {ex}")
                return {"position_id": p["position_id"], "order_ref": ref, "status": "UNCERTAIN"}

    def cancel_all(self) -> list:
        out = []
        for od in self.store.orders(statuses=ACTIVE_ORDER_STATES, limit=None):
            try:
                out.append({od["order_ref"]: self.e.gw.cancel(od["order_ref"])})
                self._set_order(od["order_ref"], status="CANCEL_REQUESTED", detail="Cancel-all control")
            except Exception as ex:
                out.append({od["order_ref"]: str(ex)})
        return out
