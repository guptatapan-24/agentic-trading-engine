"""Which strategy type did well in which kind of market, from the nightly replays. Says "not sure" unless the evidence is
strong: results are compared per week (trades of one week share one market) and corrected for the number of questions asked.
"""
from bisect import bisect_left
from collections import defaultdict

MIN_TRADES, MIN_WEEKS, FALSE_DISCOVERIES = 15, 8, 0.10
SUITS, DOES_NOT_SUIT, NOT_SURE = "SUITS", "DOES_NOT_SUIT", "NOT_SURE"


def table():
    """{(strategy_key, timeframe, market_type): {trades, weeks, win_rate, average_return, cautious_return, verdict}}.

    average_return is the mean result of a trade as a share of its largest possible loss, after charges, with every week
    weighted equally. The market type is the one known before the trade was opened."""
    from apps.intelligence.models import MarketDay, StudyTrade
    from apps.intelligence.services.market_day import UNCLEAR, UNDERLYING
    from apps.intelligence.services.stats import bh_adjust, mean, partial_pool, sample_variance, signflip_pvalue

    market = list(MarketDay.objects.filter(underlying=UNDERLYING).order_by("day").values_list("day", "market_type"))
    days = [day for day, _ in market]
    cells = defaultdict(list)
    rows = StudyTrade.objects.filter(setup__active=True, max_loss__gt=0).order_by("pk").values_list(
        "setup__strategy_key", "setup__timeframe", "opened_day", "net_pnl", "max_loss")
    for key, timeframe, opened, net, loss in rows:
        i = bisect_left(days, opened) - 1
        if i >= 0 and (opened - days[i]).days <= 7 and market[i][1] != UNCLEAR:
            cells[(key, timeframe, market[i][1])].append((opened.isocalendar()[:2], float(net) / float(loss)))
    out, tests, pool = {}, [], []
    for cell, values in sorted(cells.items()):
        by_week = defaultdict(list)
        for week, value in values:
            by_week[week].append(value)
        weekly = [mean(v) for _, v in sorted(by_week.items())]
        out[cell] = {"trades": len(values), "weeks": len(weekly), "win_rate": sum(v > 0 for _, v in values) / len(values),
                     "average_return": mean(weekly), "verdict": NOT_SURE}
        pool.append({"key": cell, "n": len(weekly), "mean": mean(weekly), "var": sample_variance(weekly)})
        if len(values) >= MIN_TRADES and len(weekly) >= MIN_WEEKS:
            tests += [(cell, SUITS, signflip_pvalue(weekly, "positive", seed=11)), (cell, DOES_NOT_SUIT, signflip_pvalue(weekly, "negative", seed=11))]
    for (cell, verdict, _), adjusted in zip(tests, bh_adjust([p for _, _, p in tests])):
        if adjusted is not None and adjusted <= FALSE_DISCOVERIES:
            out[cell]["verdict"] = verdict
    pooled = partial_pool(pool)
    for cell, row in out.items():
        row["cautious_return"] = pooled[cell]["shrunk_mean"]   # pulled towards the average of all cells: small samples count less
    return out
