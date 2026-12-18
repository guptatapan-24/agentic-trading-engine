"""What the AI calls cost, from our own call log. Read-only; never returns prompt or answer text."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.intelligence.models import LlmRunLog


def _money(value):
    return str(Decimal(value or 0).quantize(Decimal("0.000001")))  # SQLite returns sums with float noise


def _totals(rows):
    return rows.annotate(requests=Count("id"), failures=Count("id", filter=~Q(status="OK")), cost=Sum("cost_usd"),
                         tokens_in=Sum("input_tokens"), tokens_out=Sum("output_tokens"),
                         tokens_thinking=Sum("thinking_tokens"))


def _row(row, **names):
    return {**{name: row[key] for name, key in names.items()}, "requests": row["requests"], "failures": row["failures"],
            "cost_usd": _money(row["cost"]), "tokens_in": row["tokens_in"] or 0,
            "tokens_out": row["tokens_out"] or 0, "tokens_thinking": row["tokens_thinking"] or 0}


def usage_summary(days=14):
    rows = LlmRunLog.objects.filter(created_at__gte=timezone.now() - timedelta(days=days)).order_by()
    total = rows.aggregate(requests=Count("id"), cost=Sum("cost_usd"))
    # Grouped by UTC day, like the daily budget (spent_today_usd).
    by_day = _totals(rows.annotate(day=TruncDate("created_at", tzinfo=timezone.get_default_timezone())).values("day"))
    return {
        "days": days, "requests": total["requests"], "cost_usd": _money(total["cost"]),
        # Priced at 0 although tokens were used: the real bill is higher than the figure shown.
        "requests_without_cost": rows.filter(cost_usd=0, input_tokens__gt=0).count(),
        "by_day": [_row(r, day="day") for r in by_day.order_by("day")],
        "by_model": [_row(r, model="model", provider="provider")
                     for r in _totals(rows.values("model", "provider")).order_by("-cost", "model")],
        "by_purpose": [_row(r, purpose="scope") for r in _totals(rows.values("scope")).order_by("-cost", "scope")],
        "by_status": {r["status"]: r["n"] for r in rows.values("status").annotate(n=Count("id"))},
    }
