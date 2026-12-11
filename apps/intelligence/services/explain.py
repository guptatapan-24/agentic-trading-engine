"""Plain-English explanation helpers shared by the review, commentary, report, daily and weekly code (readability
redesign, Stream B). Everything here is deterministic: the story comes from `story.build_story` (Stream A), the
template explanation is the AI-free fallback (contract §3), and the formatting helpers make IST times and money
strings for display. Nothing here calls a model or the network.
"""
import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

REASON_CODES = ("ENTERED_AGAINST_MODEL", "INCOMPLETE_STRUCTURE", "PRICE_NEAR_SHORT_STRIKE", "PRICE_BREACHED_SHORT_STRIKE",
                "TIME_DECAY", "PRICE_MOVE", "VOLATILITY_CHANGE", "SLIPPAGE", "COSTS", "GAVE_BACK_PROFIT", "EXIT_TIMING",
                "NEWS_WINDOW_IMPACT", "EVENT_DURING_TRADE", "QUOTES_STALE")
NEWS_CODES = {"NEWS_WINDOW_IMPACT", "EVENT_DURING_TRADE"}
VERDICTS = ("GOOD_TRADE", "LUCKY_WIN", "UNLUCKY_LOSS", "BAD_TRADE", "NOT_ENOUGH_INFO")
VERDICT_LABELS = {"GOOD_TRADE": "Good trade", "LUCKY_WIN": "Lucky win", "UNLUCKY_LOSS": "Unlucky loss",
                  "BAD_TRADE": "Bad trade", "NOT_ENOUGH_INFO": "Not enough information"}
# Plain phrases for reason codes, used where a sentence is built from counts (weekly, daily common thread).
REASON_PHRASES = {
    "ENTERED_AGAINST_MODEL": "were entered against the model's advice",
    "INCOMPLETE_STRUCTURE": "had a missing leg (incomplete structure)",
    "PRICE_NEAR_SHORT_STRIKE": "saw the price come close to a sold strike",
    "PRICE_BREACHED_SHORT_STRIKE": "saw the price cross a sold strike",
    "TIME_DECAY": "were affected by time decay",
    "PRICE_MOVE": "were moved by the underlying's price",
    "VOLATILITY_CHANGE": "were moved by a change in volatility",
    "SLIPPAGE": "lost money to slippage",
    "COSTS": "were hurt by costs",
    "GAVE_BACK_PROFIT": "gave back much of their peak profit",
    "EXIT_TIMING": "were affected by exit timing",
    "NEWS_WINDOW_IMPACT": "moved in a news window",
    "EVENT_DURING_TRADE": "had a scheduled event while open",
    "QUOTES_STALE": "had stale prices for part of the time",
}
EXPLAIN_WHY_MAX = 5
NEXT_TIME_MAX = 3


# ---- formatting ------------------------------------------------------------------------------------------
def _dt(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def ist(value, with_date=True):
    """'8 Dec, 10:21 AM' in IST (no seconds, no microseconds). Empty string when unknown."""
    moment = _dt(value)
    if moment is None:
        return ""
    if moment.tzinfo is None:
        from datetime import timezone as dt_tz

        moment = moment.replace(tzinfo=dt_tz.utc)
    local = moment.astimezone(IST)
    clock = local.strftime("%I:%M %p").lstrip("0")
    return f"{local.day} {local:%b}, {clock}" if with_date else clock


def iso_seconds(value):
    """ISO-8601 UTC without microseconds (technical fields)."""
    moment = _dt(value)
    if moment is None:
        return None
    return moment.replace(microsecond=0).isoformat()


def _indian_group(integer_digits):
    if len(integer_digits) <= 3:
        return integer_digits
    head, tail = integer_digits[:-3], integer_digits[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts) + "," + tail


def money(value, currency):
    """'₹1,23,456.78' for INR, '$1,234.50' for USD, '12.00 EUR' otherwise; '' when the value is unknown."""
    try:
        number = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return ""
    sign = "-" if number < 0 else ""
    whole, frac = f"{abs(number):.2f}".split(".")
    if currency == "INR":
        return f"{sign}₹{_indian_group(whole)}.{frac}"
    grouped = f"{int(whole):,}"
    if currency == "USD":
        return f"{sign}${grouped}.{frac}"
    return f"{sign}{grouped}.{frac} {currency}"


def signed_money(value, currency):
    text = money(value, currency)
    try:
        return ("+" + text) if text and Decimal(str(value)) > 0 else text
    except (InvalidOperation, TypeError, ValueError):
        return text


def verdict_label(code, so_far=False):
    label = VERDICT_LABELS.get(code or "", "")
    if label and so_far and code != "NOT_ENOUGH_INFO":
        return f"{label} so far"
    return label or None


def words(text):
    return len(str(text or "").split())


# ---- Stream A entry points (imported lazily; never raise) ----------------------------------------------
def unavailable_story(reason):
    return {"version": "S1", "available": False, "reason": reason}


def safe_story(episode, now=None, include_news=True):
    """Stream A's `build_story`. `include_news=False` for list/live views (news impact reads price bars and may store it)."""
    try:
        from .story import build_story
    except ImportError:
        return unavailable_story("the story builder is not installed")
    try:
        story = build_story(episode, now=now, include_news=include_news)
        return story if isinstance(story, dict) else unavailable_story("no story")
    except Exception:
        logger.exception("intelligence: story failed for episode %s", getattr(episode, "pk", None))
        return unavailable_story("the story could not be built")


def safe_news_for_episode(episode, now=None):
    try:
        from .context_view import news_impact_for_episode
    except ImportError:
        return None
    try:
        return list(news_impact_for_episode(episode, now=now) or [])
    except Exception:
        logger.exception("intelligence: news impact failed for episode %s", getattr(episode, "pk", None))
        return None


def safe_news_for_day(zone, day):
    try:
        from .context_view import news_impact_for_day
    except ImportError:
        return None
    try:
        return list(news_impact_for_day(zone, day) or [])
    except Exception:
        logger.exception("intelligence: news impact failed for %s %s", zone, day)
        return None


def episode_news(episode, story, now=None):
    """News impact items for a trade: the dedicated function when it exists, else the story's own list."""
    items = safe_news_for_episode(episode, now=now)
    if items is None:
        items = list((story or {}).get("news") or [])
    return [i for i in items if isinstance(i, dict)]


# ---- fact keys ---------------------------------------------------------------------------------------
def flat(value, prefix, out):
    """Dotted keys with numeric list indexes (`story.reasons.0.impact`, contract §1)."""
    if isinstance(value, dict):
        for key, item in value.items():
            flat(item, f"{prefix}.{key}", out)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            flat(item, f"{prefix}.{index}", out)
    else:
        out[prefix] = value
    return out


def story_facts(story):
    """`story.*` keys (news excluded: it has its own `news.*` group), plus IST display strings for its times."""
    out = {}
    if not story or not story.get("available"):
        out["story.available"] = False
        if story and story.get("reason"):
            out["story.reason"] = str(story["reason"])[:200]
        return out
    try:
        from .story import flatten_story  # Stream A's flattener is the contract for `story.*` keys

        out.update(flatten_story({k: v for k, v in story.items() if k != "news"}, prefix="story"))
    except ImportError:
        flat({k: v for k, v in story.items() if k != "news"}, "story", out)
    outcome = story.get("outcome") or {}
    for name, value in (("as_of", story.get("as_of")), ("best_at", outcome.get("best_at")), ("worst_at", outcome.get("worst_at"))):
        if value:
            out[f"story.times.{name}_ist"] = ist(value)
    return out


def news_facts(items):
    out = {"news.count": len(items)}
    for index, item in enumerate(items[:8]):
        base = f"news.{index}"
        keep = {k: item.get(k) for k in ("item_id", "published_at", "source", "title", "kind", "relevance", "topic", "plain")}
        keep["published_ist"] = ist(item.get("published_at"))
        keep["reaction"] = item.get("reaction") or {}
        keep["trades"] = [{k: t.get(k) for k in ("episode_id", "pnl_change", "currency")} for t in (item.get("trades") or [])[:6]]
        flat(keep, base, out)
    return out


def story_reasons(story):
    return [r for r in ((story or {}).get("reasons") or []) if isinstance(r, dict) and r.get("code")]


def story_from_facts(facts):
    """Rebuild the parts of a story that grounding needs from flat `story.*` keys (golden eval cases)."""
    reasons, index = [], 0
    while f"story.reasons.{index}.code" in facts:
        reasons.append({"code": facts[f"story.reasons.{index}.code"], "direction": facts.get(f"story.reasons.{index}.direction"),
                        "impact": facts.get(f"story.reasons.{index}.impact"), "plain": facts.get(f"story.reasons.{index}.plain")})
        index += 1
    nxt, index = [], 0
    while f"story.next_time_template.{index}" in facts:
        nxt.append(facts[f"story.next_time_template.{index}"])
        index += 1
    available = bool(facts.get("story.available", bool(reasons)))
    return {"version": facts.get("story.version", "S1"), "available": available, "reasons": reasons,
            "is_open": bool(facts.get("story.is_open")), "currency": facts.get("story.currency"),
            "verdict": {"code": facts.get("story.verdict.code"), "so_far": bool(facts.get("story.verdict.so_far"))},
            "headline_template": facts.get("story.headline_template"), "next_time_template": nxt}


# ---- the template explanation (AI-free fallback) ---------------------------------------------------
def _why_direction(direction):
    return direction if direction in ("helped", "hurt", "neutral") else "neutral"


def template_explain(story):
    """Contract §3 fallback: headline from `headline_template`, why from `reasons[:5].plain`, next time from
    `next_time_template`. Source TEMPLATE."""
    if not story or not story.get("available"):
        return {"headline": "Not enough information to explain this trade yet.", "verdict": "NOT_ENOUGH_INFO",
                "why": [], "next_time": [], "analyst_note": "", "source": "TEMPLATE",
                "unavailable_reason": (story or {}).get("reason") or "no story"}
    verdict = (story.get("verdict") or {}).get("code") or "NOT_ENOUGH_INFO"
    why = []
    for index, reason in enumerate(story_reasons(story)[:EXPLAIN_WHY_MAX]):
        why.append({"text": reason.get("plain") or reason["code"].replace("_", " ").lower(),
                    "direction": _why_direction(reason.get("direction")), "reason_code": reason["code"],
                    "evidence_refs": [f"story.reasons.{index}.code"]})
    return {"headline": story.get("headline_template") or verdict_label(verdict, (story.get("verdict") or {}).get("so_far")) or "",
            "verdict": verdict if verdict in VERDICTS else "NOT_ENOUGH_INFO", "why": why,
            "next_time": [str(t) for t in (story.get("next_time_template") or [])[:NEXT_TIME_MAX]],
            "analyst_note": "", "source": "TEMPLATE"}


def latest_explain(review):
    explain = getattr(review, "explain", None) or {}
    return explain if isinstance(explain, dict) and explain.get("headline") else None
