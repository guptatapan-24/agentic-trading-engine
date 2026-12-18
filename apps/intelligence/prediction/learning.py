"""The learning engine: trains in the background, sits an exam on weeks it has never seen, and stays locked until it has
earned its place (ASSISTANT_PLAN.md, section 5). Small linear models in numpy: with about 70 independent weeks of history
anything larger would memorise, not learn. It improves forecasts only; it never places, sizes or stops a trade.

Examples are the 5-session stretches of every replayed setup. Stretches of the same week share one market, so every
comparison is made per week and its uncertainty is measured over weeks, never over examples.
"""
import logging
from datetime import timedelta

from django.utils import timezone

from . import windows

logger = logging.getLogger(__name__)
METHOD = "1"
HORIZON = 5
FIRST_EXAM_WEEK = 26        # weeks of history needed before the first exam question
RETRAIN_WEEKS = 4
MIN_EXAM_WEEKS = 12
PENALTY = 20.0
ALPHA = 0.05
NEEDED = {"examples": 5000, "weeks": 100, "real_trades": 60, "real_weeks": 8, "silent_weeks": 8}
MARKET = ("log_volatility", "iv_rank", "trend_strength_adx", "return_20_days_pct", "implied_vs_actual",
          "term_structure_slope", "up_signals")
VARIANTS = {"SHARED": False, "PER_STRATEGY": True}   # may each strategy type react to the market in its own way?


def latest(kind):
    from apps.intelligence.models import MlModel

    return MlModel.objects.filter(kind=kind).order_by("-created_at", "-pk").first()


def _market_row(numbers):
    return [windows.state_of(numbers)[0], *[numbers.get(name) for name in MARKET[1:]]]


# ---- a small penalised logistic regression ---------------------------------------------------------------------------
def design(market, names, per_strategy, scaler):
    """Feature matrix: the market (standardised), which setup it is, and optionally market x strategy type."""
    import numpy as np

    mean, spread, columns = scaler
    z = np.where(np.isnan(market), 0.0, (market - mean) / spread)
    flags = np.array([[name in row for name in columns] for row in names], dtype=float)
    parts = [np.ones((len(z), 1)), z, flags]
    if per_strategy:
        parts += [z * flags[:, [i]] for i, name in enumerate(columns) if name.startswith("strategy:")]
    return np.hstack(parts)


def make_scaler(market, names):
    import numpy as np

    known = ~np.isnan(market)
    count = np.maximum(known.sum(axis=0), 1)
    mean = np.where(known, market, 0).sum(axis=0) / count
    spread = np.sqrt(np.where(known, (market - mean) ** 2, 0).sum(axis=0) / count)
    return mean, np.where(spread > 1e-9, spread, 1.0), sorted({name for row in set(names) for name in row})


def predict(x, beta):
    import numpy as np

    return 1 / (1 + np.exp(-np.clip(x @ beta, -30, 30)))


def fit_logistic(x, y, penalty=PENALTY, steps=30):
    import numpy as np

    beta, ridge = np.zeros(x.shape[1]), np.full(x.shape[1], penalty)
    ridge[0] = 1e-6                      # the overall level is not penalised
    for _ in range(steps):
        p = predict(x, beta)
        step = np.linalg.solve((x * (p * (1 - p))[:, None]).T @ x + np.diag(ridge), x.T @ (y - p) - ridge * beta)
        beta = beta + step
        if np.abs(step).max() < 1e-8:
            break
    return beta


# ---- data ------------------------------------------------------------------------------------------------------------
def _names(setup):
    return f"strategy:{setup.strategy_key}", f"profile:{setup.risk_profile}", f"timeframe:{setup.timeframe}"


class Data:
    """Every setup with enough trades, as one daily series each, on the shared calendar of market days."""

    def __init__(self, history=None):
        import numpy as np
        from apps.intelligence.models import StudySetup

        from .forecasts import MIN_TRADES, History, setup_results

        self.history = history or History()
        days = self.history.days
        self.market = np.array([[np.nan if v is None else float(v) for v in _market_row(row.numbers)] for row in self.history.rows],
                               dtype=float).reshape(-1, len(MARKET))
        self.setups, self.trades = [], 0
        for setup in StudySetup.objects.filter(active=True).order_by("pk"):
            results = setup_results(setup)
            self.trades += len(results)
            if len(results) >= MIN_TRADES:
                daily = np.array(self.history.daily(results))
                size = float(np.abs(daily[daily != 0]).mean()) if np.count_nonzero(daily) else 1.0
                self.setups.append((setup, daily, _names(setup), size))
        weeks = [day.isocalendar()[:2] for day in days]
        self.week_starts = [i for i in range(1, len(days)) if weeks[i] != weeks[i - 1]]
        self.weeks = len(set(weeks))

    def questions(self):
        """The first session of every exam week: late enough to have history, early enough to know the answer."""
        return [i for n, i in enumerate(self.week_starts) if n >= FIRST_EXAM_WEEK and i + HORIZON <= len(self.history.days)]

    def examples(self, end):
        """All stretches with a result that were complete before session `end`."""
        import numpy as np

        market, names, won = [np.zeros((0, len(MARKET)))], [], [np.zeros(0)]
        for _, daily, setup_names, _ in self.setups:
            sums = windows.stretch_sums(daily, HORIZON, end)[1:]
            used = np.nonzero(sums)[0]
            market.append(self.market[used])                  # the close before the stretch begins
            names += [setup_names] * len(used)
            won.append((sums[used] > 0).astype(float))
        return np.vstack(market), names, np.concatenate(won)


def _fit(data, end, per_strategy):
    market, names, won = data.examples(end)
    if len(won) < 200 or won.min() == won.max():
        return None
    scaler = make_scaler(market, names)
    return scaler, fit_logistic(design(market, names, per_strategy, scaler), won)


# ---- exams -----------------------------------------------------------------------------------------------------------
def _verdict(weekly, tries=1):
    """Mean weekly improvement and its lower bound, stricter the more versions were tried. Passing means that even the
    lower bound is an improvement."""
    from apps.intelligence.services.stats import bootstrap_ci

    mean, low, high = bootstrap_ci(weekly, seed=7, resamples=4000, alpha=2 * ALPHA / tries)
    return {"weeks": len(weekly), "improvement": mean, "low": low, "high": high,
            "passed": low is not None and len(weekly) >= MIN_EXAM_WEEKS and low > 0}


def _relative(improvement, base):
    average = sum(base) / len(base) if base else 0
    return improvement / average if improvement is not None and average else None


def exam_ranges(data, methods):
    """Ask every method for a range at the start of each unseen week, from what was known then.

    methods: {name: prepare(end)}; prepare returns None, or options(i) -> keyword arguments of `windows.outcomes` for setup i.
    Returns {name: {weekly_loss, coverage, questions}}; losses are relative to the setup's usual daily result."""
    import numpy as np

    loss, right, asked = {m: [] for m in methods}, dict.fromkeys(methods, 0), 0
    for end in data.questions():
        options = {m: prepare(end) for m, prepare in methods.items()}
        if any(option is None for option in options.values()):
            continue
        week = {m: [] for m in methods}
        for i, (_, daily, _, size) in enumerate(data.setups):
            if np.count_nonzero(daily[:end]) < 8:
                continue
            actual = daily[end:end + HORIZON].sum()
            asked += 1
            for m, option in options.items():
                values, weights, _ = windows.outcomes(daily, data.history.states, end, HORIZON, **option(i))
                quantiles = windows.weighted_quantiles(values, weights)
                week[m].append(windows.pinball(actual, quantiles) / size)
                right[m] += quantiles[0] - 1e-9 <= actual <= quantiles[2] + 1e-9
        for m in methods:
            if week[m]:
                loss[m].append(float(np.mean(week[m])))
    return {m: {"weekly_loss": loss[m], "coverage": right[m] / asked if asked else None, "questions": asked} for m in methods}


def similarity_exam(data):
    """Does weighting past weeks by how similar their market was beat treating all weeks alike?"""
    results = exam_ranges(data, {"LONG_RUN": lambda end: lambda i: {"similar": False}, "SIMILAR": lambda end: lambda i: {"similar": True}})
    base = results["LONG_RUN"]["weekly_loss"]
    verdict = _verdict([a - b for a, b in zip(base, results["SIMILAR"]["weekly_loss"])])
    return {**verdict, "relative": _relative(verdict["improvement"], base), "right_share": {m: r["coverage"] for m, r in results.items()},
            "questions": results["SIMILAR"]["questions"]}


def win_chance_exam(data, simple):
    """Every version of the learning engine against the simple method, retrained every few weeks on the past only."""
    import numpy as np

    def version(per_strategy):
        memory, blocks = {}, data.questions()[::RETRAIN_WEEKS]

        def prepare(end):
            block = [i for i in blocks if i <= end][-1]
            if block not in memory:
                memory[block] = _fit(data, block, per_strategy)
            if memory[block] is None:
                return None
            scaler, beta = memory[block]
            rows = np.repeat(data.market[[end - 1]], len(data.setups), axis=0)
            chances = predict(design(rows, [s[2] for s in data.setups], per_strategy, scaler), beta)
            return lambda i: {"similar": False, "chance": float(chances[i])}

        return prepare

    results = exam_ranges(data, {"SIMPLE": lambda end: lambda i: {"similar": simple == "SIMILAR"},
                                 **{name: version(flag) for name, flag in VARIANTS.items()}})
    base = results["SIMPLE"]["weekly_loss"]
    verdicts = {name: _verdict([a - b for a, b in zip(base, results[name]["weekly_loss"])], tries=len(VARIANTS)) for name in VARIANTS}
    best = max(VARIANTS, key=lambda name: float("-inf") if verdicts[name]["improvement"] is None else verdicts[name]["improvement"])
    return {**verdicts[best], "variant": best, "relative": _relative(verdicts[best]["improvement"], base), "variants": verdicts,
            "right_share": {m: r["coverage"] for m, r in results.items()}, "questions": results["SIMPLE"]["questions"], "against": simple}


def volatility_exam(history):
    """Next week's actual volatility against "the same as the last 20 days". Returns (exam, parameters)."""
    import numpy as np

    if len(history.rows) < 160:
        return {"weeks": 0, "passed": False, "improvement": None}, {}
    closes = np.array([row.close for row in history.rows], dtype=float)
    returns = np.diff(np.log(closes))
    log_size = lambda part: float(np.log(max(np.sqrt(np.mean(part ** 2)), 1e-5)))  # noqa: E731
    start, rows, target, simple = 21, [], [], []
    for i in range(start, len(closes)):      # standing at the close of session i
        numbers, ahead = history.rows[i].numbers, returns[i:i + HORIZON]
        logs = [np.log(numbers[k]) if numbers.get(k) else np.nan for k in ("typical_daily_range_pct", "implied_volatility_pct")]
        rows.append([log_size(returns[i - 5:i]), log_size(returns[i - 20:i]), *logs])
        target.append(log_size(ahead) if len(ahead) == HORIZON else np.nan)
        simple.append(log_size(returns[i - 20:i]))
    x, y, simple = np.array(rows), np.array(target), np.array(simple)

    def train(until):
        """Predictions for every row from a model that saw only stretches complete at the close of session `until`."""
        use = (np.arange(len(x)) + start + HORIZON <= until) & ~np.isnan(y)
        known = ~np.isnan(x[use])
        mean = np.where(known, x[use], 0).sum(axis=0) / np.maximum(known.sum(axis=0), 1)
        spread = np.sqrt(np.where(known, (x[use] - mean) ** 2, 0).sum(axis=0) / np.maximum(known.sum(axis=0), 1))
        spread = np.where(spread > 1e-9, spread, 1.0)
        z = np.hstack([np.ones((len(x), 1)), np.where(np.isnan(x), 0, (x - mean) / spread)])
        beta = np.linalg.solve(z[use].T @ z[use] + np.diag([1e-6, *[5.0] * x.shape[1]]), z[use].T @ y[use])
        # The simple rule gets the same correction for a constant error, so that the model has to earn its keep.
        return z @ beta, simple + (y[use] - simple[use]).mean(), mean, spread, beta

    days = history.days
    weeks = [i for i in range(1, len(days)) if days[i].isocalendar()[:2] != days[i - 1].isocalendar()[:2]][FIRST_EXAM_WEEK:]
    weekly = []
    for first in weeks:
        at = first - 1 - start
        if at >= 0 and not np.isnan(y[at]):
            model, base, *_ = train(first - 1)
            weekly.append(float((base[at] - y[at]) ** 2 - (model[at] - y[at]) ** 2))
    *_, mean, spread, beta = train(len(closes) - 1)
    return _verdict(weekly), {"mean": mean.tolist(), "spread": spread.tolist(), "beta": beta.tolist()}


# ---- training and unlocking ----------------------------------------------------------------------------------------------
def train(now=None):
    """Weekly: retrain, sit all exams, store the results."""
    from apps.intelligence.models import MlModel

    now = now or timezone.now()
    data = Data()
    if not data.setups or len(data.week_starts) <= FIRST_EXAM_WEEK:
        return {"skipped": "not enough replayed history yet"}
    common = dict(trained_to=data.history.days[-1], examples=data.trades, weeks=data.weeks)

    def store(kind, exam, parameters, passed):
        MlModel.objects.create(kind=kind, version=f"{kind[:3]}-{METHOD}-{now:%Y%m%d%H%M%S}", exam=exam, parameters=parameters, passed=passed, **common)

    similarity = similarity_exam(data)
    store("SIMILARITY", similarity, {}, similarity["passed"])
    exam = win_chance_exam(data, "SIMILAR" if similarity["passed"] else "LONG_RUN")
    model, parameters = _fit(data, len(data.history.days), VARIANTS[exam["variant"]]), {}
    if model:
        (mean, spread, columns), beta = model
        parameters = {"mean": mean.tolist(), "spread": spread.tolist(), "columns": columns, "beta": beta.tolist(), "per_strategy": VARIANTS[exam["variant"]]}
    store("WIN_CHANCE", exam, parameters, exam["passed"] and bool(model))
    volatility, parameters = volatility_exam(data.history)
    store("VOLATILITY", volatility, parameters, volatility["passed"])
    return {"examples": data.trades, "weeks": data.weeks, "similarity": similarity["passed"], "win_chance": exam["passed"], "volatility": volatility["passed"]}


def chance_for(setup, numbers):
    """The learning engine's chance that the next stretch of this setup ends positive, or None without a model for it."""
    import numpy as np

    model = latest("WIN_CHANCE")
    if model is None or not model.parameters:
        return None
    p, names = model.parameters, _names(setup)
    if names[0] not in p["columns"]:
        return None
    market = np.array([[np.nan if v is None else float(v) for v in _market_row(numbers)]], dtype=float)
    x = design(market, [names], p["per_strategy"], (np.array(p["mean"]), np.array(p["spread"]), p["columns"]))
    return float(predict(x, np.array(p["beta"]))[0])


def silent_running():
    """Saved forecasts of the learning engine against the simple method's of the same mornings, one morning a week."""
    from apps.intelligence.models import Forecast

    from .forecasts import simple_method

    simple, pairs = simple_method(), {}
    recent = timezone.localdate() - timedelta(weeks=26)
    for row in Forecast.objects.filter(target="SETUP", scored_at__isnull=False, method__in=("ML", simple), made_on__gte=recent).order_by("made_on", "pk"):
        pairs.setdefault((row.strategy_key, row.risk_profile, row.timeframe, row.made_on), {})[row.method] = row
    first, weeks = {}, {}
    for (*setup, made_on), pair in sorted(pairs.items(), key=lambda item: item[0][3]):
        week = made_on.isocalendar()[:2]
        if len(pair) < 2 or first.setdefault(week, made_on) != made_on:
            continue
        loss = {m: windows.pinball(r.actual, (r.low, r.middle, r.high)) for m, r in pair.items()}
        weeks.setdefault(week, []).append((loss[simple] - loss["ML"]) / max(pair[simple].high - pair[simple].low, 1.0))
    weekly = [sum(v) / len(v) for v in weeks.values()]
    return {"weeks": len(weekly), "improvement": sum(weekly) / len(weekly) if weekly else None}


def _real_progress():
    from apps.intelligence.knowledge import trades

    found = trades.search()
    problems = trades.problems_of(found)
    good = [e for e in found if e.closed_at and not trades.is_serious(problems.get(e.pk))]
    return len(good), len({e.closed_at.date().isocalendar()[:2] for e in good})


def progress():
    """The five conditions, each with where we are. Unlocked only while all five hold, so the engine also locks itself again."""
    model = latest("WIN_CHANCE")
    trades, weeks = _real_progress()
    silent, exam = silent_running(), model.exam if model else {}
    conditions = [
        {"key": "examples", "label": "Replayed example trades", "have": model.examples if model else 0, "need": NEEDED["examples"]},
        {"key": "weeks", "label": "Different market weeks", "have": model.weeks if model else 0, "need": NEEDED["weeks"]},
        {"key": "real_trades", "label": "Finished paper or live trades", "have": trades, "need": NEEDED["real_trades"],
         "weeks": weeks, "weeks_needed": NEEDED["real_weeks"]},
        {"key": "exam", "label": "Better than the simple method on weeks it has never seen", "passed": bool(model and model.passed),
         "exam_weeks": exam.get("weeks", 0), "relative": exam.get("relative")},
        {"key": "silent", "label": "Still better while running silently", "have": silent["weeks"], "need": NEEDED["silent_weeks"],
         "better": silent["improvement"] is not None and silent["improvement"] > 0},
    ]
    for c in conditions:
        if c["key"] != "exam":
            c["passed"] = c["have"] >= c["need"] and c.get("weeks", 0) >= c.get("weeks_needed", 0) and c.get("better", True)
    return {"unlocked": all(c["passed"] for c in conditions), "conditions": conditions,
            "last_trained": model.created_at if model else None, "trained_to": model.trained_to if model else None}


def overview():
    """Progress, exams, replays and our record, for the screens."""
    from apps.intelligence.models import StudySetup, StudyTrade

    from .forecasts import preferred_method, track_record

    def exam(kind):
        row = latest(kind)
        return None if row is None else {"passed": row.passed, "trained_to": row.trained_to,
                                         **{k: row.exam.get(k) for k in ("weeks", "relative", "right_share", "questions")}}

    rows = StudySetup.objects.filter(active=True)
    first = rows.order_by("first_session").values_list("first_session", flat=True).first()
    last = rows.order_by("last_session").values_list("last_session", flat=True).first()
    return {**progress(), "method": preferred_method(), "track_record": track_record(), "market_record": track_record(target="MARKET"),
            "exams": {kind: exam(kind) for kind in ("SIMILARITY", "WIN_CHANCE", "VOLATILITY")},
            "replays": {"setups": rows.count(), "trades": StudyTrade.objects.filter(setup__active=True).count(), "from": first, "to": last}}
