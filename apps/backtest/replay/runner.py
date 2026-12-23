"""Drive a `ReplayStrategy` over completed sessions and summarise what it did."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings

from apps.strategies.option_analytics import rps as rps_engine

from .broker import ReplayBroker
from .chain import ReplayChain, SpreadModel
from .charges import DatedCharges
from .data import IST, SESSION_CLOSE, SESSION_OPEN, TimescaleReader, chain_features_before, load_session
from .margin import MarginConfig, describe as describe_margin
from .strategy import ReplayStrategy

TIMEFRAME_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}


@dataclass
class ReplayConfig:
    symbol: str
    definition_key: str
    parameters: dict
    timeframe: str
    capital: Decimal
    cost_multiplier: Decimal = Decimal("1")
    half_spread: Decimal = Decimal("0.25")
    thin_volume: int = 1000
    max_quote_age: timedelta = timedelta(minutes=5)
    fill_wait: timedelta = timedelta(minutes=5)
    daily_fill_after: time = SESSION_OPEN
    feature_sessions: int = field(default_factory=lambda: int(getattr(settings, "REMOTE_FEATURE_SESSIONS", 500)))


def bar_times(session: date, timeframe: str) -> list[datetime]:
    """The end of every completed bar of `timeframe` in one NSE session (09:15-15:30 IST)."""
    close = datetime.combine(session, SESSION_CLOSE, tzinfo=IST)
    minutes = TIMEFRAME_MINUTES.get(str(timeframe))
    if minutes is None:
        return [close]   # a daily bar is evaluated once, on the close
    times, at = [], datetime.combine(session, SESSION_OPEN, tzinfo=IST) + timedelta(minutes=minutes)
    while at <= close:
        times.append(at)
        at += timedelta(minutes=minutes)
    if not times or times[-1] < close:
        times.append(close)   # the session's last, shorter bar
    return times


class DailyFeatureWindow:
    """`rps.daily_features` over exactly the window live reads for a decision on `session`.

    Live asks the remote source for the candles from midnight UTC of (decision day - (2 x sessions + 10) days) up to
    midnight UTC of the decision day, so the window is cut by calendar day and never includes the decision session.
    """

    def __init__(self, daily_rows: list[dict], sessions: int):
        self.rows = daily_rows
        self.span = timedelta(days=int(sessions) * 2 + 10)

    def for_session(self, session: date):
        start = session - self.span
        return rps_engine.daily_features([row for row in self.rows if start <= row["session"] < session])


def replay(config: ReplayConfig, reader: TimescaleReader, sessions: list[date], *, times_for=None,
           seed_entered_expiries=(), keep_decisions=False, on_session=None, margin_tape=None):
    """Replay `sessions` in order. Returns the strategy (trades, funnel, warnings, decisions) and the equity rows.

    `margin_tape` (a `MarginTape`) only watches: after each session it records what the capital report needs.
    """
    spread = SpreadModel(half_spread=Decimal(str(config.half_spread)), thin_volume=int(config.thin_volume))
    broker = ReplayBroker(DatedCharges(cost_multiplier=config.cost_multiplier), max_wait=config.fill_wait)
    strategy = ReplayStrategy(
        definition_key=config.definition_key, parameters=config.parameters, timeframe=config.timeframe,
        capital=config.capital, broker=broker, daily_fill_after=config.daily_fill_after,
    )
    strategy.entered_expiries |= {str(item) for item in seed_entered_expiries}
    strategy.keep_decisions = keep_decisions
    equity = []
    if not sessions:
        return strategy, equity
    span = timedelta(days=int(config.feature_sessions) * 2 + 10)
    features = DailyFeatureWindow(reader.daily_bars(config.symbol, sessions[0] - span, sessions[-1]),
                                  config.feature_sessions)
    chain_table = reader.chain_feature_table(config.symbol, sessions[0] - timedelta(days=30), sessions[-1])
    min_dte = int(config.parameters.get("entry_min_dte", 0) or 0)

    def prepare(session):
        """Read one session (spot, expiries, the nearest and the first tradeable expiry's candles)."""
        data = load_session(reader, config.symbol, session)
        listed = [expiry for expiry in data.expiries if expiry >= session]
        for expiry in {*listed[:1], *[e for e in listed if (e - session).days >= min_dte][:1]}:
            data.contracts(expiry)
        return data

    # The next session is read while this one is replayed: the database wait overlaps the decision work.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="backtest-prefetch") as pool:
        upcoming = pool.submit(prepare, sessions[0])
        for index, session in enumerate(sessions, start=1):
            data = upcoming.result()
            if index < len(sessions):
                upcoming = pool.submit(prepare, sessions[index])
            if not data.spot_close:
                strategy._warn("SESSION_WITHOUT_SPOT_DATA")
            else:
                chain = ReplayChain(data, symbol=config.symbol, spread=spread, max_quote_age=config.max_quote_age)
                strategy.begin_session(chain, features.for_session(session), chain_features_before(chain_table, session))
                for at in (times_for(session) if times_for else bar_times(session, config.timeframe)):
                    strategy.on_bar(at)
                equity.append(strategy.end_session())
                if data.repaired_minutes:
                    strategy.warnings["SPOT_REPAIRED_FROM_OPTIONS_MINUTES"] = (
                        strategy.warnings.get("SPOT_REPAIRED_FROM_OPTIONS_MINUTES", 0) + data.repaired_minutes)
                    strategy.warnings["SESSIONS_WITH_FROZEN_SPOT"] = strategy.warnings.get("SESSIONS_WITH_FROZEN_SPOT", 0) + 1
                if margin_tape is not None:
                    margin_tape.observe(data, strategy, features.rows)
            if on_session:
                on_session(index, len(sessions))
    return strategy, equity


def summarise(strategy: ReplayStrategy, equity: list[dict], capital: Decimal) -> dict:
    trades = strategy.trades
    nets = [Decimal(trade["net_pnl"]) for trade in trades]
    wins = [value for value in nets if value > 0]
    losses = [value for value in nets if value <= 0]
    peak, max_drawdown = capital, Decimal("0")
    for point in equity:
        value = Decimal(point["equity"])
        peak = max(peak, value)
        max_drawdown = max(max_drawdown, peak - value)
    net = sum(nets, Decimal("0"))
    gross = sum((Decimal(trade["gross_pnl"]) for trade in trades), Decimal("0"))
    charges = sum((Decimal(trade["charges"]) for trade in trades), Decimal("0"))
    exits: dict[str, int] = {}
    for trade in trades:
        exits[trade["exit_reason"]] = exits.get(trade["exit_reason"], 0) + 1
    money = lambda value: str(Decimal(value).quantize(Decimal("0.01")))  # noqa: E731
    return {
        "trades": len(trades),
        "wins": len(wins),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "gross_pnl": money(gross),
        "charges": money(charges),
        "net_pnl": money(net),
        "return_pct": round(float(net / capital * 100), 2) if capital else None,
        "average_net": money(net / len(trades)) if trades else None,
        "best_trade": money(max(nets)) if nets else None,
        "worst_trade": money(min(nets)) if nets else None,
        "profit_factor": round(float(sum(wins) / -sum(losses)), 2) if wins and losses and sum(losses) < 0 else None,
        "max_drawdown": money(max_drawdown),
        "max_drawdown_pct": round(float(max_drawdown / peak * 100), 2) if peak else None,
        "charges_share_of_gross_pct": round(float(charges / gross * 100), 1) if gross > 0 else None,
        "exit_reasons": exits,
        "decision_funnel": dict(sorted(strategy.funnel.items(), key=lambda item: -item[1])),
        "sessions_replayed": len(equity),
        "open_at_end": strategy.position is not None,
    }


def assumptions(config: ReplayConfig, spread: SpreadModel | None = None, charges: DatedCharges | None = None,
                margin: MarginConfig | None = None) -> dict:
    spread = spread or SpreadModel(half_spread=Decimal(str(config.half_spread)), thin_volume=int(config.thin_volume))
    charges = charges or DatedCharges(cost_multiplier=config.cost_multiplier)
    return {
        "data": "1-minute option and index candles from the remote market-data database (read-only)",
        "point_in_time": "a candle stamped t is used from the end of its minute (t floored + 1 minute)",
        "bars": "intraday bars end every timeframe step from 09:15 IST; a daily bar is evaluated once at 15:30",
        "quotes": spread.describe(),
        "quote_max_age_minutes": config.max_quote_age.total_seconds() / 60,
        "iv": "per-candle derived IV from the database",
        "spot": ("the stored index minute; where the stored series stands still for 3+ minutes while options trade, "
                 "spot = ATM strike + call - put of the same minute (nearest expiry); the count is in the notes"),
        "strikes": "candles are read for strikes within 1,200 points of the day's spot range; a held leg outside it is read on its own",
        "fills": (f"market orders fill on the contract's next candle within {config.fill_wait.total_seconds() / 60:g} "
                  "minutes at the modelled ask (buy) or bid (sell); nothing fills after 15:30, so a decision on the last bar "
                  "(and every daily decision) fills at the next session's open"),
        "entries": "all legs or none; protection legs first",
        "exits": "shorts bought back first; legs left open after their expiry settle at intrinsic value",
        "lot_size": "the candle's contract multiplier when present, else the exchange lot size for the contract's expiry (NIFTY 75, then 65 for expiries after 30 Dec 2025)",
        "capital": str(config.capital),
        "charges": charges.describe(),
        "decision_logic": "the live entry, ranking and exit functions, called unchanged",
        "margin": describe_margin(margin or MarginConfig.from_env()),
        "not_modelled": ["queue position and partial fills", "price impact of our own orders",
                         "event-risk factor (its source table is empty, live scores it 0 too)",
                         "broker-side rejections, margin shortfalls included: the capital needed is reported, never enforced"],
    }
