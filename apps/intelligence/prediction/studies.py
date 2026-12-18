"""Nightly replays of every option strategy type over our whole option history.

The engine's own decision and fill code (`apps.backtest.replay`) is called unchanged. This file only decides which setups
to replay, reads each market day once for all of them, and remembers where every setup stopped. A setup resumes from the
last bar on which it held nothing, so a study built night by night is identical to one built in a single run.
"""
import hashlib
import json
import logging
import time as clock
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)
SYMBOL = "NIFTY"                      # the only symbol whose lot sizes the replay engine knows
CAPITAL = Decimal("1000000")
PROFILES = ("CONSERVATIVE", "NEUTRAL", "AGGRESSIVE")
TIMEFRAMES = ("5m", "15m", "1h", "1d")
FIRST_DAY = date(2020, 1, 1)
WARM_DAYS = 30
DECISION_CODE = ("strategies/option_analytics/*.py", "strategies/option_execution.py", "strategies/option_templates.py",
                 "strategies/risk_profile_presets.json", "backtest/replay/*.py")


def setups():
    """[(strategy_key, risk_profile, timeframe, parameters)]. Types without risk profiles run with their default settings."""
    from apps.strategies.option_templates import AUTO_OPTION_STRATEGY_KEY, COMMON_DEFAULTS, OPTION_TEMPLATES
    from apps.strategies.risk_profiles import ELIGIBLE_DEFINITION_KEYS, resolve_parameters

    out = []
    for key in [*OPTION_TEMPLATES, AUTO_OPTION_STRATEGY_KEY]:
        if key in ELIGIBLE_DEFINITION_KEYS:
            variants = [(profile, resolve_parameters(profile, key)) for profile in PROFILES]
        else:
            variants = [("DEFAULT", {})]
        for profile, parameters in variants:
            own = OPTION_TEMPLATES.get(key, {}).get("parameter_defaults", {})
            out += [(key, profile, timeframe, {**COMMON_DEFAULTS, **own, **parameters, "lots": 1}) for timeframe in TIMEFRAMES]
    return out


def code_version():
    """Fingerprint of the decision code: when trading logic changes, old replays no longer describe it."""
    digest = hashlib.sha256()
    apps = Path(__file__).resolve().parents[2]
    for pattern in DECISION_CODE:
        for path in sorted(apps.glob(pattern)):
            digest.update(path.name.encode() + path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def _version(code, parameters):
    return hashlib.sha256((code + json.dumps(parameters, sort_keys=True, default=str)).encode()).hexdigest()


def sync_setups():
    """The setups of today's code and settings, created when missing. Superseded ones go once their successor is ready."""
    from apps.intelligence.models import StudySetup

    code, wanted = code_version(), []
    for key, profile, timeframe, parameters in setups():
        row, _ = StudySetup.objects.get_or_create(symbol=SYMBOL, strategy_key=key, risk_profile=profile, timeframe=timeframe,
                                                  version=_version(code, parameters), defaults={"parameters": parameters})
        wanted.append(row)
    return wanted


class _SharedChain:
    """One ReplayChain for all setups of a day; building the same chain rows once saves most of the work."""

    def __init__(self, chain):
        self._chain, self._rows = chain, {}

    def __getattr__(self, name):
        return getattr(self._chain, name)

    def chain(self, parameters, expiration, at):
        key = (int(parameters.get("option_strike_count", 21)), expiration, at)
        if key not in self._rows:
            self._rows[key] = self._chain.chain(parameters, expiration, at)
        found = self._rows[key]
        return None if found is None else {**found, "rows": [dict(row) for row in found["rows"]]}


class _Runner:
    """A ReplayStrategy that can be stopped and resumed."""

    def __init__(self, setup):
        from apps.backtest.replay.broker import ReplayBroker
        from apps.backtest.replay.charges import DatedCharges
        from apps.backtest.replay.data import SESSION_OPEN
        from apps.backtest.replay.strategy import ReplayStrategy

        self.setup = setup
        self.strategy = ReplayStrategy(definition_key=setup.strategy_key, parameters=setup.parameters, timeframe=setup.timeframe,
                                       capital=CAPITAL, broker=ReplayBroker(DatedCharges(), max_wait=timedelta(minutes=5)),
                                       daily_fill_after=SESSION_OPEN)
        point = setup.checkpoint or {}
        self.resume = datetime.fromisoformat(point["at"]) if point else None
        self.strategy.realised_net = Decimal(point.get("realised_net", "0"))
        self.strategy.entered_expiries = set(point.get("entered_expiries", []))
        self.point, self.seen = dict(point), 0
        self.funnel = {}

    @property
    def start(self):
        return self.resume.date() if self.resume else FIRST_DAY

    def _mark(self, at):
        strategy = self.strategy
        if strategy.position is None and strategy.pending_entry is None:
            self.point = {"at": at.isoformat(), "realised_net": str(strategy.realised_net),
                          "entered_expiries": sorted(strategy.entered_expiries)[-40:]}

    def day(self, session, chain, features, chain_features):
        from apps.backtest.replay.data import IST, SESSION_CLOSE, SESSION_OPEN
        from apps.backtest.replay.runner import bar_times

        new = self.setup.last_session is None or session > self.setup.last_session
        self.strategy.begin_session(chain, features, chain_features)
        if self.resume is None or session > self.resume.date():
            self._mark(datetime.combine(session, SESSION_OPEN, tzinfo=IST))
        for at in bar_times(session, self.setup.timeframe):
            if self.resume is not None and at <= self.resume:
                continue
            status = self.strategy.on_bar(at)["status"]
            if new:
                self.funnel[status] = self.funnel.get(status, 0) + 1
            self._mark(at)
        self.strategy.end_session()
        self._mark(datetime.combine(session, SESSION_CLOSE, tzinfo=IST) + timedelta(minutes=1))

    def save(self, session, done):
        from apps.intelligence.models import StudySetup, StudyTrade

        trades = [_row(self.setup, trade) for trade in self.strategy.trades[self.seen:]]
        self.seen = len(self.strategy.trades)
        funnel = dict(self.setup.funnel)
        for status, count in self.funnel.items():
            funnel[status] = funnel.get(status, 0) + count
        with transaction.atomic():
            StudyTrade.objects.bulk_create(trades, ignore_conflicts=True)
            values = dict(checkpoint=self.point, funnel=funnel, last_session=session, sessions=self.setup.sessions + done,
                          first_session=self.setup.first_session or self.first)
            StudySetup.objects.filter(pk=self.setup.pk).update(**values)


def _row(setup, trade):
    from apps.backtest.replay.data import IST
    from apps.intelligence.models import StudyTrade

    selected = trade["entry"].get("selected") or {}
    opened, closed = datetime.fromisoformat(trade["opened_at"]), datetime.fromisoformat(trade["closed_at"])
    units = int(min(abs(Decimal(str(leg["quantity"]))) for leg in trade["legs"]))
    number = lambda value: None if value in (None, "", "None") else round(float(value), 4)  # noqa: E731
    return StudyTrade(
        setup=setup, structure=trade["structure"], opened_at=opened, closed_at=closed, opened_day=opened.astimezone(IST).date(),
        closed_day=closed.astimezone(IST).date(), expiry=date.fromisoformat(trade["expiry"]), units=units,
        gross_pnl=Decimal(trade["gross_pnl"]), charges=Decimal(trade["charges"]), net_pnl=Decimal(trade["net_pnl"]),
        max_loss=None if trade.get("max_loss") in (None, "", "None") else Decimal(str(trade["max_loss"])).quantize(Decimal("0.01")),
        exit_reason=trade["exit_reason"][:64],
        entry={"decided_at": trade["entry"]["decided_at"], "score": number(trade["entry"].get("entry_score")),
               "credit": number(trade["entry_credit"]), "spot": number(trade["entry"].get("spot")),
               "pop": number(selected.get("pop_percent")), "tqs": number(selected.get("tqs"))},
    )


def run_slice(reader=None, seconds=480, until=None):
    """Replay as many market days as fit in `seconds`. Safe to stop at any point and to run again."""
    from apps.backtest.replay.chain import ReplayChain, SpreadModel
    from apps.backtest.replay.data import TimescaleReader, chain_features_before, load_session
    from apps.backtest.replay.runner import DailyFeatureWindow

    own = reader is None
    reader = reader or TimescaleReader()
    started = clock.monotonic()
    try:
        sessions = reader.completed_sessions(FIRST_DAY, until or date.today())
        rows = sync_setups()
        if not sessions:
            return {"status": "NO_HISTORY"}
        behind = [_Runner(row) for row in rows if row.last_session is None or row.last_session < sessions[-1]]
        if not behind:
            return _finish(rows, sessions[-1])
        # The least advanced setups go first, so one slice never mixes the first build with the newest day.
        oldest = min(runner.setup.last_session or FIRST_DAY for runner in behind)
        group = [runner for runner in behind if (runner.setup.last_session or FIRST_DAY) == oldest]
        todo = [day for day in sessions if day >= min(runner.start for runner in group)]
        span = timedelta(days=int(getattr(settings, "REMOTE_FEATURE_SESSIONS", 500)) * 2 + 10)
        window = DailyFeatureWindow(reader.daily_bars(SYMBOL, todo[0] - span, todo[-1]), int(getattr(settings, "REMOTE_FEATURE_SESSIONS", 500)))
        chain_table = reader.chain_feature_table(SYMBOL, todo[0] - timedelta(days=WARM_DAYS), todo[-1])
        spread = SpreadModel(half_spread=Decimal(str(getattr(settings, "BACKTEST_HALF_SPREAD", "0.25"))),
                             thin_volume=int(getattr(settings, "BACKTEST_THIN_VOLUME", 1000)))
        done, last = 0, None
        for session in todo:
            if last is not None and last > oldest and clock.monotonic() - started > seconds:
                break
            data = load_session(reader, SYMBOL, session)
            active = [runner for runner in group if runner.start <= session]
            if data.spot_close:
                chain = _SharedChain(ReplayChain(data, symbol=SYMBOL, spread=spread, max_quote_age=timedelta(minutes=5)))
                features, chain_features = window.for_session(session), chain_features_before(chain_table, session)
                for runner in active:
                    runner.day(session, chain, features, chain_features)
            last, done = session, done + (session > oldest)
        for runner in group:
            runner.first = sessions[0]
            runner.save(max(last, oldest), done)
        result = {"status": "WORKING", "days": done, "setups": len(group), "reached": last.isoformat(), "newest": sessions[-1].isoformat()}
        if last == sessions[-1] and len(group) == len(behind):
            result.update(_finish(sync_setups(), sessions[-1]))
        return result
    finally:
        if own:
            reader.close()


def _finish(rows, newest):
    """Switch to the caught-up studies and drop the ones they replace (replays can always be rebuilt)."""
    from apps.intelligence.models import StudySetup

    ids = [row.pk for row in rows if row.last_session and row.last_session >= newest]
    if len(ids) == len(rows):
        with transaction.atomic():
            StudySetup.objects.filter(pk__in=ids, active=False).update(active=True)
            StudySetup.objects.filter(symbol=SYMBOL).exclude(pk__in=ids).delete()
        return {"status": "READY", "newest": newest.isoformat()}
    return {"status": "WORKING"}
