"""How much money a replayed strategy really needed in a Zerodha account. Report only: nothing here changes a trade.

The rules are the margin model's own `BacktestCapitalPlanner` (vendored unchanged in `apps.backtest.zerodha_margin`):
at every fill, at 15:30 every session and at 09:15 on expiry days, the open book is margined (scenario SPAN + exposure,
plus the expiry-day ELM) and the deposit it needs is blocked margin minus the cash the account holds. A buy pays its
premium first; a sale's credit arrives only after the fill.

The planner needs the market and every open leg's mark at those moments, and a replay keeps only one session's candles in
memory. So `MarginTape.observe` is called once per session, after the replay is done with it, and records exactly those
values; `MarginTape.report` then runs the planner on the replay's own fills.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from apps.backtest.zerodha_margin.margin_model import (
    BacktestCapitalPlanner, Leg, MarginConfig, MarketSnapshot, ZerodhaMarginCalculator, ewma_vol, local_time,
    plan_capital,
)

from .charges import DatedCharges
from .data import IST, SESSION_CLOSE, SESSION_OPEN, SessionData

MARK_MAX_AGE = timedelta(hours=7)
PLANNER_NAME = "replay"


def _naive(moment: datetime) -> datetime:
    return local_time(moment)


def _aware(moment: datetime | None) -> str | None:
    return None if moment is None else moment.replace(tzinfo=IST).isoformat()


def _money(value) -> str:
    return str(Decimal(f"{float(value):.2f}"))


def _kind(right: str) -> str:
    return "CE" if right == "C" else "PE"


def _leg_key(symbol: str, leg: dict) -> tuple:
    return (symbol, date.fromisoformat(str(leg["expiration"])[:10]), _kind(leg["right"]), float(Decimal(str(leg["strike"]))))


def describe(cfg: MarginConfig) -> dict:
    return {
        "enforced": False,
        "use": "reported only: the capital each trade and the whole run needed; no trade is skipped or rejected for margin",
        "engine": ("the broker's Zerodha margin model (vendored copy): NSE's 16 SPAN scenarios priced with Black-76, "
                   "NSE exposure margin, and the 2% expiry-day ELM on short options"),
        "events": "every fill, 15:30 every session, 09:15 on expiry days",
        "funding": "a buy pays its premium first; a sale's credit arrives after the fill; legs left to expiry settle at intrinsic",
        "marks": ("candle close at the event; 09:15 uses the session's first candle and first spot, 15:30 the last "
                  "candle and last spot (the same marks as the equity curve and the expiry settlement)"),
        "iv": "solved from each mark with the model's forward (the candle's derived IV is not used)",
        "price_scan_range": ("max(9.3%, 6 x sqrt 2 x EWMA daily sigma, lambda 0.995, of the daily index closes before "
                             "the session) x previous close"),
        "previous_close": ("the last 1-minute index close of the previous session; on the first day of the stored "
                           "history there is none, so that session's first spot is used (counted in the summary)"),
        "exposure_notional": cfg.exposure_notional,
        "safety_buffer_pct": round(cfg.safety_buffer * 100, 2),
        "lots_fit": "starting capital / (recommended deposit / lots), rounded down; margin scales with lots, brokerage does not",
        "config": cfg.to_dict(),
    }


class MarginTape:
    """Records, per session, the market and leg marks the capital planner will ask for, then runs it."""

    def __init__(self, symbol: str, *, charges: DatedCharges | None = None, cfg: MarginConfig | None = None):
        self.symbol = symbol
        self.cfg = cfg or MarginConfig.from_env()
        self.calc = ZerodhaMarginCalculator(cfg=self.cfg)
        self.dated_charges = charges or DatedCharges()
        self.sessions: list[date] = []
        self.error: str | None = None
        self._markets: dict[datetime, MarketSnapshot] = {}
        self._marks: dict[tuple[datetime, tuple], float] = {}
        self._last_mark: dict[tuple, float] = {}
        self._seen_trades = 0
        self._closes: list[tuple[date, float]] | None = None
        self.sessions_without_previous_close = 0

    # ------------------------------------------------------------------------------------------ recording
    def observe(self, data: SessionData, strategy, daily_rows) -> None:
        """Record one finished session. Never raises: a failure is kept and reported by `report`."""
        if self.error:
            return
        try:
            self._observe(data, strategy, daily_rows)
        except Exception as exc:  # noqa: BLE001 - the replay itself must never fail because of the report
            self.error = f"{data.session}: {type(exc).__name__}: {exc}"

    def _market_inputs(self, session: date, daily_rows, first_spot):
        if self._closes is None:
            self._closes = [(row["session"], float(row["close"])) for row in daily_rows if row.get("close") is not None]
        closes = [close for day, close in self._closes if day < session]
        if not closes:
            if first_spot is None:
                raise ValueError("no index close before the session and no spot in it")
            self.sessions_without_previous_close += 1
            return float(first_spot), None, None
        if len(closes) < 2:
            return closes[-1], None, None
        daily, annual = ewma_vol(closes)
        return closes[-1], daily, annual

    def _observe(self, data: SessionData, strategy, daily_rows):
        session = data.session
        prev_close, sigma_daily, sigma_annual = self._market_inputs(
            session, daily_rows, data.spot_close[0] if data.spot_close else None)
        opens = datetime.combine(session, SESSION_OPEN, tzinfo=IST)
        closes = datetime.combine(session, SESSION_CLOSE, tzinfo=IST)

        # Every leg that was open at some moment of this session: trades closed today, and what is still held.
        legs = [leg for trade in strategy.trades[self._seen_trades:] for leg in trade["legs"]]
        self._seen_trades = len(strategy.trades)
        if strategy.position is not None:
            legs += strategy.position["legs"]
        moments = {opens, closes}
        for leg in legs:
            for fill in leg.get("fills") or []:
                stamp = datetime.fromisoformat(fill["at"]).astimezone(IST)
                if not fill.get("settlement") and stamp.date() == session:
                    moments.add(stamp)

        for moment in sorted(moments):
            # A fill at 15:30 shares its moment with the close: the close's marks are used for both.
            at_open, at_close = moment == opens, moment >= closes
            if at_open:
                spot = data.spot_close[0] if data.spot_close else None
            elif at_close:
                spot = data.last_spot()
            else:
                spot = data.spot_at(moment) or (data.spot_close[0] if data.spot_close else None)
            if spot is None:
                raise ValueError(f"no spot at {moment.isoformat()}")
            key = _naive(moment)
            self._markets[key] = MarketSnapshot(now=key, spot=float(spot), prev_close=prev_close,
                                                sigma_daily=sigma_daily, sigma_annual=sigma_annual)
            for leg in legs:
                leg_key = _leg_key(self.symbol, leg)
                contract = data.contract(leg_key[1], leg["strike"], leg["right"])
                candle = None
                if contract is not None and contract.candles:
                    if at_open:
                        candle = contract.candles[0]
                    elif at_close:
                        candle = contract.latest(closes + timedelta(minutes=1), MARK_MAX_AGE)
                    else:
                        candle = contract.latest(moment, MARK_MAX_AGE)
                if candle is not None:
                    mark = float(candle.close)
                    self._last_mark[leg_key] = mark
                elif leg_key in self._last_mark:
                    mark = self._last_mark[leg_key]
                elif leg.get("entry_price") is not None:
                    mark = float(leg["entry_price"])
                else:
                    continue   # not filled yet at this moment, so the planner will not ask for it
                self._marks[(key, leg_key)] = mark
        self.sessions.append(session)

    # --------------------------------------------------------------------------------- planner callbacks
    def _market(self, moment: datetime) -> MarketSnapshot:
        try:
            return self._markets[moment]
        except KeyError:
            raise ValueError(f"no market recorded at {moment.isoformat()}") from None

    def _price(self, moment: datetime, leg: Leg) -> float:
        try:
            return self._marks[(moment, leg.key())]
        except KeyError:
            raise ValueError(f"no mark recorded for {leg.label()} at {moment.isoformat()}") from None

    def _charges(self, side, price, quantity, when, exercise=False) -> float:
        day = _naive(when).date() if isinstance(when, datetime) else when
        parts = self.dated_charges.option_fill(day, side, Decimal(str(price)), Decimal(abs(int(quantity))),
                                               exercise=exercise)
        return float(parts["total"])

    def orders(self, strategy) -> list[dict]:
        """The replay's own fills (settlements excluded: the planner settles expiring legs itself)."""
        books = [trade["legs"] for trade in strategy.trades]
        if strategy.position is not None:
            books.append(strategy.position["legs"])
        out = []
        for legs in books:
            for leg in legs:
                for fill in leg.get("fills") or []:
                    if fill.get("settlement"):
                        continue
                    units = int(Decimal(str(fill["quantity"])))
                    out.append({
                        "ts": datetime.fromisoformat(fill["at"]), "strategy": PLANNER_NAME, "underlying": self.symbol,
                        "expiry": date.fromisoformat(str(leg["expiration"])[:10]), "kind": _kind(leg["right"]),
                        "strike": float(Decimal(str(leg["strike"]))), "qty": units if fill["side"] == "BUY" else -units,
                        "price": float(Decimal(str(fill["price"]))), "lot_size": int(leg.get("lot_size") or 0),
                    })
        return out

    # ------------------------------------------------------------------------------------------- report
    def report(self, strategy, equity: list[dict], *, capital, lots) -> dict:
        """{"summary": run capital, "trades": {sequence: entry margin}, "equity": {session: margin, deposit}}."""
        if self.error:
            raise ValueError(f"margin inputs could not be recorded ({self.error})")
        capital = Decimal(str(capital))
        orders = self.orders(strategy)
        timeline, result = [], None
        if orders:
            planner = BacktestCapitalPlanner(self.calc, self._market, self._price, self.sessions,
                                             charges=self._charges, cfg=self.cfg)
            result = planner.run(orders)[PLANNER_NAME]
            timeline = result.timeline
        per_session = self._per_session(timeline, equity)
        trades = {trade["sequence"]: self._trade(trade, timeline) for trade in strategy.trades}

        required = result.required_deposit if result else 0.0
        recommended = result.recommended_deposit if result else 0.0
        lots = Decimal(str(lots or 1))
        net = sum((Decimal(trade["net_pnl"]) for trade in strategy.trades), Decimal("0"))
        summary = {
            "source": self.calc.span_engine.name,
            "required_deposit": _money(required),
            "recommended_deposit": _money(recommended),
            "binding_at": _aware(result.peak_at) if result else None,
            "binding_reason": result.peak_reason if result else None,
            "peak_blocked": _money(result.peak_blocked if result else 0.0),
            "return_on_recommended_pct": round(float(net) / recommended * 100, 2) if recommended > 0 else None,
            "starting_capital": _money(capital),
            "lots": str(lots),
            "lots_fit_starting_capital": (int(capital * lots / Decimal(str(recommended))) if recommended > 0 else None),
            "sessions_short": sum(1 for row in per_session.values() if Decimal(row["deposit_needed"]) > capital),
            "planner_net_pnl": _money(result.net_pnl if result else 0.0),
            "sessions_without_previous_close": self.sessions_without_previous_close,
        }
        return {"summary": summary, "trades": trades, "equity": per_session}

    def _per_session(self, timeline, equity) -> dict:
        by_day: dict[date, list] = {}
        for row in timeline:
            by_day.setdefault(row["ts"].date(), []).append(row)
        out, cash = {}, 0.0
        for point in equity:
            day = date.fromisoformat(point["session_date"])
            rows = by_day.get(day)
            if rows:
                blocked = max(row["blocked"] for row in rows)
                need = max(row["deposit_needed"] for row in rows)
                cash = rows[-1]["cash"]
            else:
                blocked, need = 0.0, -cash
            out[point["session_date"]] = {"margin_blocked": _money(blocked), "deposit_needed": _money(max(0.0, need))}
        return out

    def _trade(self, trade: dict, timeline) -> dict:
        legs, entry_fills = [], []
        for leg in trade["legs"]:
            key = _leg_key(self.symbol, leg)
            legs.append(Leg(self.symbol, key[1], key[2], key[3], int(Decimal(str(leg["quantity"]))),
                            price=float(Decimal(str(leg["entry_price"]))), lot_size=int(leg.get("lot_size") or 0)))
            entry_fills.append(datetime.fromisoformat(leg["fills"][0]["at"]))
        opened = _naive(datetime.fromisoformat(trade["opened_at"]))
        plan = plan_capital(trade["structure"], legs, self._market(opened), self.calc, cfg=self.cfg,
                            charges=self._charges)
        first, closed = _naive(min(entry_fills)), _naive(datetime.fromisoformat(trade["closed_at"]))
        held = [row for row in timeline if first <= row["ts"] <= closed]
        peak = max(held, key=lambda row: row["blocked"]) if held else None
        margin = plan.margin
        return {
            "source": self.calc.span_engine.name,
            "at": _aware(opened),
            "span": round(margin.span, 2),
            "exposure": round(margin.exposure, 2),
            "expiry_day_elm": round(margin.expiry_day_elm, 2),
            "blocked": round(margin.blocked, 2),
            "premium_paid": round(margin.premium_paid, 2),
            "premium_received": round(margin.premium_received, 2),
            "entry_cash_hedge_first": round(plan.entry_hedge_first, 2),
            "expiry_day_addon": round(plan.expiry_day_addon, 2),
            "peak_blocked_while_open": round(peak["blocked"], 2) if peak else None,
            "peak_at": _aware(peak["ts"]) if peak else None,
        }
