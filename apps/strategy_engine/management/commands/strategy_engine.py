"""manage.py strategy_engine <list-strategies | check-ibkr | evaluate-once | verify-paper>  (reference CLI, section 17c).

verify-paper places ONE real order on a paper (DU...) account and cancels it. It is meant to be run by the desk
(rollout step 4), never by an automated job.
"""
import json
import time

from django.core.management.base import BaseCommand, CommandError


def _dump(x):
    from apps.strategy_engine.core.models import jsonable
    return json.dumps(jsonable(x), indent=2, default=str)


class Command(BaseCommand):
    help = "Strategy Engine verification commands (list-strategies, check-ibkr, evaluate-once, verify-paper)"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["list-strategies", "check-ibkr", "evaluate-once", "verify-paper"])

    def handle(self, *args, **opts):
        getattr(self, opts["action"].replace("-", "_"))()

    def list_strategies(self):
        from apps.strategy_engine.core.strategies import FAMILIES, STRATEGIES
        for s in STRATEGIES:
            self.stdout.write(f"{s.sid:<26} {FAMILIES[s.family]:<16} {s.instrument:<9} "
                              f"{'defined risk' if s.defined_risk else 'open-ended risk'}")

    def check_ibkr(self):
        from apps.strategy_engine.service import engine
        e = engine()
        st = e.gw.status()
        out = {"status": st}
        if st.get("connected"):
            cfg = e.config()
            from apps.strategy_engine.core.data_hub import DataHub
            ms = DataHub(e.gw, cfg.registry, e.scores, e.events).collect(with_options=True)
            out.update({"spot": ms.spot, "spot_ts": ms.spot_ts, "market_data_type": ms.market_data_type,
                        "lot_from_contract_details": None if not ms.chain else ms.chain.get("lot_size"),
                        "multiplier": None if not ms.chain else ms.chain.get("multiplier"),
                        "units_per_lot": ms.lot_size(), "quotes": len(ms.quotes), "daily_sessions": len(ms.daily),
                        "account": {k: v for k, v in (ms.account or {}).items() if k in ("NetLiquidation", "AvailableFunds", "currency")},
                        "inputs": {k: {"available": v.available, "note": v.note} for k, v in ms.inputs.items()}})
        self.stdout.write(_dump(out))

    def evaluate_once(self):
        from apps.strategy_engine.service import engine
        e = engine()
        run = e.evaluate("cli")                         # never places orders; does not count toward hysteresis
        self.stdout.write(f"run {run['run_id']}  regime {run['regime']['confirmed']} (observed {run['regime']['observed']}, "
                          f"confidence {run['regime']['confidence']})  connected {run['connected']}")
        for sid, r in run["strategies"].items():
            best = max((o["stage"] for o in r["opportunities"]), default="-",
                       key=lambda s: ["UNSUITABLE", "NO_SIGNAL", "REJECTED", "AWAITING_DATA", "VALIDATED",
                                      "APPROVED_FOR_REVIEW", "EXECUTION_ELIGIBLE", "-"].index(s))
            self.stdout.write(f"  {sid:<26} {r['regime_fit']['fit']:<12} {len(r['opportunities']):>3} candidates  best {best:<20} {r['explanation'][:90]}")

    def verify_paper(self):
        """One non-marketable 1-lot put BUY at Rs 0.05 on a strike whose bid is >= Rs 1 (so it cannot fill), confirm the
        acknowledgement, cancel, confirm the cancel, record `paper_lifecycle_verified`. Refuses on any non-DU account.
        NSE accepts option quantities only in whole lots, so the reference's '1 unit' becomes one lot (QUANT_CHANGES)."""
        from apps.strategy_engine.core.calendar import now_ist
        from apps.strategy_engine.core.models import OrderSpec
        from apps.strategy_engine.service import engine
        e = engine()
        st = e.gw.status()
        if not st.get("connected"):
            raise CommandError("IBKR not connected")
        if not (st.get("paper_account") and st.get("paper_session")):
            raise CommandError(f"verify-paper refuses: account {st.get('account')!r} / session mode {st.get('mode')} is not paper")
        ch = e.gw.option_chain()
        if not ch.get("lot_size"):
            raise CommandError("IBKR gave no lot size")
        spot = e.gw.index_quote()["price"]
        exp = next(x for x in ch["expirations"] if x > now_ist().date())
        strikes = [k for k in ch["strikes"] if spot * 0.93 <= k <= spot * 0.97]
        quotes = [q for q in e.gw.option_quotes([exp], strikes) if q.right == "P" and q.bid and q.bid >= 1.0 and q.con_id]
        if not quotes:
            raise CommandError("No far-OTM put with a bid >= Rs 1 to place a non-marketable order against")
        q = min(quotes, key=lambda x: x.strike)
        ref = f"FF-verify-{now_ist():%Y%m%d%H%M%S}"
        leg = {"con_id": q.con_id, "sec_type": "OPT", "expiry": q.expiry, "strike": q.strike, "right": "P", "side": "BUY"}
        spec = OrderSpec(ref, [leg], int(ch["lot_size"]), 0.05, action="BUY")
        self.stdout.write(f"Placing {ref}: BUY {int(ch['lot_size'])} x {q.expiry} {q.strike}P @ 0.05 (bid {q.bid}) on {st['account']}")
        e.gw.place(spec)
        status = None
        for _ in range(20):
            time.sleep(1.5)
            s = e.gw.order_status(ref)
            status = s and s["status"]
            if status in ("Submitted", "PreSubmitted"):
                break
            if status in ("Filled", "Inactive", "Cancelled", "ApiCancelled"):
                raise CommandError(f"Unexpected status {status}: {s}")
        if status not in ("Submitted", "PreSubmitted"):
            raise CommandError(f"No acknowledgement from IBKR (last status {status}); check TWS and cancel {ref}")
        e.gw.cancel(ref)
        for _ in range(20):
            time.sleep(1.5)
            s = e.gw.order_status(ref)
            if s and s["status"] in ("Cancelled", "ApiCancelled"):
                e.store.set_setting("paper_lifecycle_verified", {"at": now_ist().isoformat(timespec="seconds"),
                                                                  "account": st["account"], "order_ref": ref})
                e.store.log_decision(None, None, ref, "CONTROL", "PAPER_VERIFIED", "verify-paper: acknowledged and cancelled")
                self.stdout.write(self.style.SUCCESS("Paper order routing verified and recorded."))
                return
        raise CommandError(f"Cancel not confirmed for {ref}; check TWS")
