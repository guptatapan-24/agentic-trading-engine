"""Point-in-time context for one trade (R18): what was known when it was entered, what was scheduled ahead, and what
arrived while it was open, plus the deterministic `ctx.*` metrics derived from that.

Reads stored `ContextItem` rows only. It never calls a source, and it never uses an item published after the moment it
is describing as "known". A trade with no stored context says so (`available: false` with the reason) instead of
guessing, and every metric that cannot be computed is simply absent.
"""
import statistics
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.intelligence.models import ContextItem, EpisodeContext

from .session import zone_of

NEWS_KINDS = ("NEWS", "ANNOUNCEMENT")
NEWS_LOOKBACK_HOURS = 24
UPCOMING_DAYS = 14
CENTRAL_BANK_HORIZON_DAYS = 30
BASELINE_DAYS = 30
MIN_BASELINE_DAYS = 10
NEWS_LIMIT = 8
EVENT_LIMIT = 12
# Which calendar countries matter to which exchange: home country at medium impact or more, and for India also the
# United States at high impact (a Fed decision moves Indian markets).
HOME = {"XNSE": {"IN"}, "XNYS": {"US"}}
ALSO_HIGH = {"XNSE": {"US"}, "XNYS": set()}


def relevant_event(item, zone):
    """Is this calendar entry worth showing for an exchange? Home country at medium+, selected others only at high."""
    country = item.region or ""
    if country in HOME.get(zone, set()):
        return item.impact in ("medium", "high")
    return country in ALSO_HIGH.get(zone, set()) and item.impact == "high"


def relevant_news_q(zone, symbols):
    regions = set(HOME.get(zone, set())) | {"GLOBAL"}
    q = Q(region__in=regions)
    for symbol in symbols:
        q |= Q(symbol_index__contains=f"|{symbol}|")
    return q


def _line(item, when_attr):
    when = getattr(item, when_attr, None) or item.published_at or item.event_time
    return {"id": item.pk, "kind": item.kind, "source": item.source, "at": when.isoformat() if when else None,
            "title": item.title, "impact": item.impact or None, "event_type": item.event_type or None,
            "region": item.region or None, "symbols": list(item.symbols or [])[:3]}


def _stories(qs, limit):
    """Newest first, one item per story (near-duplicate headlines share a story key)."""
    seen, out = set(), []
    for item in qs.order_by("-published_at", "-pk")[:limit * 6]:
        key = item.story_key or f"id:{item.pk}"
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _distinct_story_count(qs):
    return len({(i.story_key or f"id:{i.pk}") for i in qs.only("pk", "story_key")})


def _burst_zscore(zone, symbols, opened_at, count_24h):
    """How unusual the 24 hours before entry were, against the same scope's previous 30 days. None with too little history."""
    first = ContextItem.objects.filter(kind__in=NEWS_KINDS).order_by("first_seen_at").values_list("first_seen_at", flat=True).first()
    window_end = opened_at - timedelta(hours=NEWS_LOOKBACK_HOURS)
    if first is None or window_end - first < timedelta(days=MIN_BASELINE_DAYS):
        return None
    counts = []
    for day in range(BASELINE_DAYS):
        end = window_end - timedelta(days=day)
        qs = ContextItem.objects.filter(kind__in=NEWS_KINDS, published_at__gt=end - timedelta(hours=24), published_at__lte=end)
        counts.append(_distinct_story_count(qs.filter(relevant_news_q(zone, symbols))))
    deviation = statistics.pstdev(counts)
    return None if deviation == 0 else round((count_24h - statistics.fmean(counts)) / deviation, 3)


def compute(instance, opened_at, closed_at, expiration=None, now=None):
    """{"block": {...frozen into the evidence pack...}, "metrics": {"ctx.*": ...}} for one trade."""
    now = now or timezone.now()
    end = closed_at or now
    zone = zone_of(instance)
    symbol = instance.instrument.symbol
    symbols = [symbol]
    seen_before_entry = ContextItem.objects.filter(first_seen_at__lte=opened_at).exists()
    if not ContextItem.objects.exists() or not seen_before_entry:
        reason = ("no outside context had been collected when this trade was entered"
                  if ContextItem.objects.exists() else "no outside context has been collected yet")
        return {"block": {"available": False, "reason": reason}, "metrics": {"ctx.available": False}}

    lookback = opened_at - timedelta(hours=NEWS_LOOKBACK_HOURS)
    news_qs = ContextItem.objects.filter(kind__in=NEWS_KINDS).filter(relevant_news_q(zone, symbols))
    known_news_qs = news_qs.filter(published_at__gt=lookback, published_at__lte=opened_at)
    known_news = _stories(known_news_qs, NEWS_LIMIT)
    hold_news = _stories(news_qs.filter(published_at__gt=opened_at, published_at__lte=end), NEWS_LIMIT)

    horizon = opened_at + timedelta(days=UPCOMING_DAYS)
    events = [e for e in ContextItem.objects.filter(kind="EVENT", event_time__gt=opened_at, event_time__lte=max(horizon, end))
              .order_by("event_time") if relevant_event(e, zone)]
    # earnings that matter fall between entry and the end of the trade; for options the structure's expiry is the end
    deadline = end
    if expiration is not None:
        from datetime import datetime, time, timezone as dt_utc

        deadline = datetime.combine(expiration, time.max, tzinfo=dt_utc.utc)
    earnings = list(ContextItem.objects.filter(kind="EARNINGS", symbol_index__contains=f"|{symbol}|",
                                               event_time__gt=opened_at - timedelta(days=1), event_time__lte=deadline).order_by("event_time"))
    ahead = [e for e in events if e.event_time <= horizon][:EVENT_LIMIT]
    in_hold_events = [e for e in events if e.event_time <= end]
    announcements = list(ContextItem.objects.filter(kind="ANNOUNCEMENT", event_type="CENTRAL_BANK",
                                                    published_at__gt=opened_at, published_at__lte=end)
                         .filter(relevant_news_q(zone, symbols)))
    earn_hold = earnings
    next_cb = next((e for e in events if e.event_type == "CENTRAL_BANK"), None)

    count_24h = _distinct_story_count(known_news_qs)
    metrics = {
        "ctx.available": True,
        "ctx.event_in_hold": bool(in_hold_events),
        "ctx.high_impact_events_in_hold": sum(1 for e in in_hold_events if e.impact == "high"),
        "ctx.macro_release_in_hold": any(e.event_type == "MACRO_RELEASE" for e in in_hold_events),
        "ctx.central_bank_in_hold": any(e.event_type == "CENTRAL_BANK" for e in in_hold_events) or bool(announcements),
        "ctx.earnings_within_dte": bool(earn_hold),
        "ctx.news_count_24h_before_entry": count_24h,
    }
    if next_cb is not None and next_cb.event_time - opened_at <= timedelta(days=CENTRAL_BANK_HORIZON_DAYS):
        metrics["ctx.days_to_central_bank_at_entry"] = round((next_cb.event_time - opened_at).total_seconds() / 86400.0, 2)
    z = _burst_zscore(zone, symbols, opened_at, count_24h)
    if z is not None:
        metrics["ctx.news_burst_zscore"] = z
    block = {
        "available": True, "zone": zone, "sources": sorted({i.source for i in known_news + hold_news + events + earn_hold}),
        "known_at_entry": [_line(i, "published_at") for i in known_news],
        "scheduled_after_entry": [_line(i, "event_time") for i in ahead] + [_line(i, "event_time") for i in earn_hold if i not in ahead][:4],
        "during_hold": [_line(i, "published_at") for i in hold_news] + [_line(i, "event_time") for i in in_hold_events[:EVENT_LIMIT]]
                       + [_line(i, "published_at") for i in announcements[:4]],
        "burst_history_days": None if z is None else BASELINE_DAYS,
        "notes": ["News is matched by region and the traded symbol; items are as published, not as judged."]}
    return {"block": block, "metrics": metrics}


def link(episode, block):
    """Freeze which stored items surrounded this trade (called once, when its evidence is frozen)."""
    if not block or not block.get("available"):
        return 0
    rows = []
    for relation, key in (("KNOWN_AT_ENTRY", "known_at_entry"), ("SCHEDULED_AFTER_ENTRY", "scheduled_after_entry"), ("DURING_HOLD", "during_hold")):
        for line in block.get(key) or []:
            rows.append(EpisodeContext(episode=episode, item_id=line["id"], relation=relation))
    EpisodeContext.objects.bulk_create(rows, ignore_conflicts=True)
    return len(rows)


# ---------------------------------------------------------------------------------------------------
# Readability redesign (Stream A): news relevance and market reaction (REDESIGN_CONTRACTS.md section 2).
#
# For each relevant NEWS / ANNOUNCEMENT item: how far the underlying moved 15 / 30 / 60 minutes AFTER it was published,
# against the move that is normal for that time of day (mean absolute move over the same window and time of day on the
# last >= 10 trading days; `baseline_n` says how many), and how much each trade open in that window gained or lost.
# Prices: latest-version LIVE MarketBar rows (read-only, bounded), else the underlying price the live monitor stored in
# EpisodeLiveSnapshot. DELAYED (paper) bars are shifted +15 minutes to wall clock, as metrics.py does, and flagged.
# Point in time (R18): only items published inside the window being described; nothing is fetched. R19: the wording is
# "after" / "during", never "caused"; a reaction is timing, not proof.
# ---------------------------------------------------------------------------------------------------
import bisect  # noqa: E402
import logging  # noqa: E402
import math  # noqa: E402
from collections import Counter  # noqa: E402
from contextlib import contextmanager  # noqa: E402
from datetime import datetime, timezone as dt_utc  # noqa: E402

logger = logging.getLogger(__name__)

NEWS_WINDOWS = (15, 30, 60)
HEADLINE_WINDOW = 30
BASELINE_MIN_DAYS = 10
BASELINE_MAX_DAYS = 20
BASELINE_LOOKBACK_DAYS = 35
RELEVANT = ("NIFTY_DIRECT", "INDIA_MARKET", "SECTOR", "GLOBAL_RISK")
NEWS_IMPACT_LIMIT = 8
CANDIDATE_LIMIT = 40
BAR_INTERVALS = (("1m", 60), ("5m", 300), ("15m", 900))
DELAY_SECONDS = 900
SNAPSHOT_TOLERANCE_SECONDS = 300
READ_TIMEOUT_MS = 5000
IMPACT_VERSION = "N1"


@contextmanager
def _bounded_reads(ms=READ_TIMEOUT_MS):
    """Statement timeout for intelligence reads of engine tables (R16). A no-op outside PostgreSQL."""
    from django.db import connection, transaction

    if connection.vendor != "postgresql":
        yield
        return
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = %s", [f"{int(ms)}ms"])
        yield


class _Series:
    """Sorted (time, value) points with an as-of lookup."""

    def __init__(self, points, tolerance, source, delayed=False, interval=None):
        points = sorted(points, key=lambda p: p[0])
        self.times = [p[0] for p in points]
        self.values = [p[1] for p in points]
        self.tolerance = timedelta(seconds=tolerance)
        self.source, self.delayed, self.interval = source, delayed, interval

    def __len__(self):
        return len(self.times)

    def at(self, moment):
        """(time, value) of the last point at or before `moment`, if it is recent enough; else None."""
        i = bisect.bisect_right(self.times, moment) - 1
        if i < 0 or moment - self.times[i] > self.tolerance:
            return None
        return self.times[i], self.values[i]


def _bar_series(instrument_id, start, end):
    from apps.market_streams.models import MarketBar

    for interval, seconds in BAR_INTERVALS:
        with _bounded_reads():
            rows = list(MarketBar.objects.filter(instrument_id=instrument_id, interval=interval, processing_mode="LIVE",
                                                 window_end__gte=start - timedelta(hours=1), window_end__lte=end + timedelta(hours=1))
                        .values_list("bar_id", "version", "window_end", "close", "market_data_type")[:40000])
        if len(rows) < 2:
            continue
        latest = {}
        for bar_id, version, window_end, close, data_type in rows:
            if bar_id not in latest or version > latest[bar_id][0]:
                latest[bar_id] = (version, window_end, close, data_type)
        delayed = any(v[3] == "DELAYED" for v in latest.values())
        points = [(we + timedelta(seconds=DELAY_SECONDS if dt == "DELAYED" else 0), float(close))
                  for _v, we, close, dt in latest.values() if close is not None]
        return _Series(points, max(2 * seconds, 120), "BARS", delayed, interval)
    return None


def _snapshot_series(instrument_id, start, end):
    """Underlying prices the live monitor stored for any trade on this instrument (fallback when bars are missing)."""
    from apps.intelligence.models import EpisodeLiveSnapshot, TradeEpisode

    episodes = dict(TradeEpisode.objects.filter(instrument_id=instrument_id, opened_at__lte=end)
                    .exclude(closed_at__lt=start).values_list("pk", "data_quality_flags")[:200])
    if not episodes:
        return None
    rows = (EpisodeLiveSnapshot.objects.filter(episode_id__in=list(episodes), observed_at__gte=start, observed_at__lte=end)
            .order_by("observed_at").values_list("observed_at", "distances")[:40000])
    points = []
    for observed_at, distances in rows:
        try:
            price = float((distances or {}).get("underlying"))
        except (TypeError, ValueError):
            continue
        if price > 0:
            points.append((observed_at, price))
    if len(points) < 2:
        return None
    delayed = any("PAPER_DELAYED_DATA" in (flags or []) for flags in episodes.values())
    return _Series(points, SNAPSHOT_TOLERANCE_SECONDS, "LIVE_SNAPSHOTS", delayed)


def price_series(instrument_id, start, end):
    """Bars first, live-monitor snapshots second, None when neither exists."""
    try:
        series = _bar_series(instrument_id, start, end)
    except Exception:
        series = None
    if series is None:
        series = _snapshot_series(instrument_id, start, end)
    return series


def _change_pct(series, t0, minutes):
    first = series.at(t0)
    last = series.at(t0 + timedelta(minutes=minutes))
    if first is None or last is None or last[0] <= first[0] or not first[1]:
        return None
    return (last[1] / first[1] - 1.0) * 100.0


def _expected_abs_pct(series, t0, minutes, zone_name):
    """Mean absolute move over the same window and local time of day on the previous trading days (newest first)."""
    tz = _tz(zone_name)
    local = t0.astimezone(tz)
    cache = series.__dict__.setdefault("_days", {})
    if zone_name not in cache:
        cache[zone_name] = sorted({t.astimezone(tz).date() for t in series.times}, reverse=True)
    days = [d for d in cache[zone_name] if d < local.date()]
    moves = []
    for day in days:
        moment = datetime.combine(day, local.timetz().replace(tzinfo=None), tzinfo=tz).astimezone(dt_utc.utc)
        change = _change_pct(series, moment, minutes)
        if change is not None:
            moves.append(abs(change))
        if len(moves) >= BASELINE_MAX_DAYS:
            break
    if len(moves) < BASELINE_MIN_DAYS:
        return None, len(moves)
    return sum(moves) / len(moves), len(moves)


def _tz(zone_name):
    from zoneinfo import ZoneInfo

    return ZoneInfo({"XNSE": "Asia/Kolkata", "XNYS": "America/New_York"}.get(zone_name, "Asia/Kolkata"))


def _label(change, expected):
    if change is None:
        return "UNAVAILABLE"
    if expected is None:
        return "UNAVAILABLE"
    if abs(change) >= 2 * expected:
        return "BIG"
    if abs(change) > expected:
        return "SMALL"
    return "NONE"


def reaction_for(series, published_at, zone_name, underlying, paper_delayed=False):
    """The `reaction` block of one news-impact item: the 30-minute window first, with all three windows listed."""
    windows = []
    for minutes in NEWS_WINDOWS:
        change = expected = None
        baseline_n = 0
        if series is not None:
            change = _change_pct(series, published_at, minutes)
            if change is not None:
                expected, baseline_n = _expected_abs_pct(series, published_at, minutes, zone_name)
        abnormal = None
        if change is not None and expected is not None:
            abnormal = math.copysign(max(0.0, abs(change) - expected), change)
        windows.append({"window_minutes": minutes, "change_pct": None if change is None else round(change, 4),
                        "expected_abs_pct": None if expected is None else round(expected, 4),
                        "abnormal_pct": None if abnormal is None else round(abnormal, 4), "baseline_n": baseline_n,
                        "label": _label(change, expected)})
    head = next(w for w in windows if w["window_minutes"] == HEADLINE_WINDOW)
    reaction = {**head, "underlying": underlying, "paper_delayed": bool(paper_delayed or (series is not None and series.delayed)),
                "source": series.source if series is not None else None, "windows": windows}
    if series is None:
        reaction["reason"] = "no stored prices for the underlying"
    elif head["change_pct"] is None:
        reaction["reason"] = "no prices in the 30 minutes after publication (market closed or data gap)"
    elif head["expected_abs_pct"] is None:
        reaction["reason"] = f"the time-of-day baseline needs {BASELINE_MIN_DAYS} trading days of prices (have {head['baseline_n']})"
    return reaction


def _pnl_series(episode_id, start, end):
    from apps.intelligence.models import EpisodeLiveSnapshot

    rows = (EpisodeLiveSnapshot.objects.filter(episode_id=episode_id, observed_at__gte=start, observed_at__lte=end)
            .exclude(mark_pnl__isnull=True).order_by("observed_at").values_list("observed_at", "mark_pnl")[:20000])
    return _Series([(t, float(v)) for t, v in rows], SNAPSHOT_TOLERANCE_SECONDS, "LIVE_SNAPSHOTS")


def _trade_change(pnl, published_at, minutes=HEADLINE_WINDOW):
    first = pnl.at(published_at)
    last = pnl.at(published_at + timedelta(minutes=minutes))
    if first is None or last is None or last[0] <= first[0]:
        return None
    return round(last[1] - first[1], 2)


def _impact_plain(item_title, reaction, trades):
    from .plain import fmt_money

    underlying = reaction.get("underlying") or "The underlying"
    change = reaction.get("change_pct")
    if change is None:
        text = f"No market reaction could be measured after this ({reaction.get('reason', 'no data')})."
    else:
        verb = "rose" if change > 0 else "fell" if change < 0 else "was unchanged"
        size = f" {abs(change):.2f}%" if change else ""
        text = f"{underlying} {verb}{size} in the {reaction['window_minutes']} minutes after this"
        if reaction.get("expected_abs_pct") is not None:
            text += f" (a typical move then is {reaction['expected_abs_pct']:.2f}%)"
        text += "."
    moved = [t for t in trades if t.get("pnl_change") is not None]
    if moved:
        parts = [f"{t['strategy']} {'gained' if t['pnl_change'] > 0 else 'lost' if t['pnl_change'] < 0 else 'was flat at'} "
                 f"{fmt_money(t['pnl_change'], t['currency'])}" for t in moved[:4]]
        text = text[:-1] + "; " + "; ".join(parts) + " in that window."
    if reaction.get("paper_delayed"):
        text += " Paper data runs about 15 minutes behind; times were aligned."
    return text


def _item_dict(item, reaction, trades):
    from apps.intelligence.context.relevance import tag_for

    tag = tag_for(item)
    return {"item_id": item.pk, "published_at": item.published_at.isoformat() if item.published_at else None,
            "source": item.source, "title": item.title, "kind": item.kind, "relevance": tag["relevance"],
            "topic": tag["topic"], "expected_effect": tag.get("expected_effect"), "relevance_source": tag["relevance_source"],
            "reaction": reaction, "trades": trades, "plain": _impact_plain(item.title, reaction, trades)}


def _relevant_items(start, end, now):
    """Relevant news published inside [start, end] and no later than now (R18), newest first, one per story."""
    qs = (ContextItem.objects.filter(kind__in=NEWS_KINDS, published_at__gt=start, published_at__lte=min(end, now))
          .order_by("-published_at", "-pk"))
    from apps.intelligence.context.relevance import tag_for

    seen, out = set(), []
    for item in qs[:CANDIDATE_LIMIT * 4]:
        key = item.story_key or f"id:{item.pk}"
        if key in seen or tag_for(item)["relevance"] not in RELEVANT:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= CANDIDATE_LIMIT:
            break
    return out


def _persist(item, reaction, trades, now):
    """Store the measured reaction once every window has passed (a partial window is never frozen)."""
    if item.published_at is None or now < item.published_at + timedelta(minutes=max(NEWS_WINDOWS)):
        return
    try:
        stored = dict(item.impact_json or {})
        merged = {t["episode_id"]: t for t in stored.get("trades") or [] if isinstance(t, dict) and t.get("episode_id")}
        merged.update({t["episode_id"]: t for t in trades})
        payload = {"version": IMPACT_VERSION, "reaction": reaction, "trades": list(merged.values()),
                   "computed_at": now.isoformat()}
        if stored.get("reaction") != reaction or stored.get("trades") != payload["trades"]:
            ContextItem.objects.filter(pk=item.pk).update(impact_json=payload)
    except Exception:
        logger.exception("intelligence: could not store the news reaction of item %s", item.pk)


def _sort_key(entry):
    abnormal = (entry["reaction"] or {}).get("abnormal_pct")
    change = max((abs(t["pnl_change"]) for t in entry["trades"] if t.get("pnl_change") is not None), default=0.0)
    return (abnormal is None, -(abs(abnormal) if abnormal is not None else 0.0), -change)


def news_impact_for_episode(episode, now=None):
    """News-impact items (contract section 2) for news published while this trade was open, with this trade's P&L change
    in the window. Newest relevant stories, measured, sorted by abnormal move. [] when there is none. Never raises."""
    import logging

    try:
        now = now or timezone.now()
        end = episode.closed_at or now
        items = _relevant_items(episode.opened_at, end, now)
        if not items:
            return []
        zone_name = "XNSE" if episode.currency == "INR" else "XNYS"
        first = min(i.published_at for i in items)
        last = max(i.published_at for i in items) + timedelta(minutes=max(NEWS_WINDOWS))
        series = price_series(episode.instrument_id, first - timedelta(days=BASELINE_LOOKBACK_DAYS), last)
        pnl = _pnl_series(episode.pk, first - timedelta(minutes=15), last)
        delayed = "PAPER_DELAYED_DATA" in (episode.data_quality_flags or [])
        out = []
        for item in items:
            reaction = reaction_for(series, item.published_at, zone_name, episode.instrument_symbol, delayed)
            trades = [{"episode_id": episode.pk, "strategy": episode.instance_name, "pnl_change": _trade_change(pnl, item.published_at),
                       "currency": episode.currency}]
            _persist(item, reaction, trades, now)
            out.append(_item_dict(item, reaction, trades))
        out.sort(key=_sort_key)
        return out[:NEWS_IMPACT_LIMIT]
    except Exception:
        logging.getLogger(__name__).exception("intelligence: news impact failed for episode %s", getattr(episode, "pk", None))
        return []


def news_impact_for_day(zone, day, now=None):
    """News-impact items for one exchange day: relevant news published that local day, the reaction of the underlying
    traded that day (the most common one), and every trade of that zone's currency open in each window."""
    import logging

    from apps.intelligence.models import TradeEpisode

    from .session import SESSIONS, window

    try:
        now = now or timezone.now()
        start, end, _open, _close = window(zone, day)
        items = _relevant_items(start, end, now)
        if not items:
            return []
        currency = SESSIONS[zone]["currency"]
        episodes = list(TradeEpisode.objects.filter(currency=currency, opened_at__lte=end).exclude(closed_at__lt=start)
                        .order_by("opened_at")[:50])
        common = Counter(e.instrument_id for e in episodes if e.instrument_id).most_common(1)
        underlying_id = common[0][0] if common else None
        underlying = next((e.instrument_symbol for e in episodes if e.instrument_id == underlying_id), None)
        first = min(i.published_at for i in items)
        last = max(i.published_at for i in items) + timedelta(minutes=max(NEWS_WINDOWS))
        series = price_series(underlying_id, first - timedelta(days=BASELINE_LOOKBACK_DAYS), last) if underlying_id else None
        pnls = {e.pk: _pnl_series(e.pk, first - timedelta(minutes=15), last) for e in episodes}
        delayed = any("PAPER_DELAYED_DATA" in (e.data_quality_flags or []) for e in episodes if e.instrument_id == underlying_id)
        out = []
        for item in items:
            reaction = reaction_for(series, item.published_at, zone, underlying, delayed)
            if underlying_id is None:
                reaction["reason"] = "no trade was open on this exchange that day, so no underlying to measure"
            trades = []
            window_end = item.published_at + timedelta(minutes=HEADLINE_WINDOW)
            for e in episodes:
                if e.opened_at <= item.published_at and (e.closed_at is None or e.closed_at >= window_end):
                    change = _trade_change(pnls[e.pk], item.published_at)
                    if change is not None:
                        trades.append({"episode_id": e.pk, "strategy": e.instance_name, "pnl_change": change, "currency": e.currency})
            _persist(item, reaction, trades, now)
            out.append(_item_dict(item, reaction, trades))
        out.sort(key=_sort_key)
        return out[:NEWS_IMPACT_LIMIT]
    except Exception:
        logging.getLogger(__name__).exception("intelligence: news impact failed for %s %s", zone, day)
        return []
