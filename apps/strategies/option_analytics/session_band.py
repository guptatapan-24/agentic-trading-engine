"""One stored ATR band per instrument, session and multiplier.

Glue between `band_engine` (pure) and the strategy runtime. Entry, exit, ledger, chart and the replay all read the band
through this module, so they all see the same numbers and the same `band_id`.

The band is built from the last daily row strictly before the session, exactly as `rps.build_observation` does. It is
stored once. If the daily input changes during the session (a late or corrected daily bar) the next call builds a band
with a different id and a later `computed_at`; the earlier row is kept.

The live path stores rows in `SessionBand`; the replay passes a `MemoryBandStore` so it never touches the database.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial
from datetime import date, datetime, time
from typing import Any, Optional
from zoneinfo import ZoneInfo

from apps.core.lazy_imports import lazy_module

from . import band_engine
from . import rps as rps_engine

# Deferred like in `rps`: the URLconf imports the reporting module, which imports this one.
np = lazy_module("numpy")

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
REFRESH_FROM = time(9, 0)    # the morning job builds the band from here ...
CHECK_FROM = time(9, 16)     # ... and the first minute after the market is open it checks it
CHECK_UNTIL = time(9, 45)    # a late worker may still check, but not all day

DAILY_BAR, OFFICIAL_CLOSE = "DAILY_BAR", "OFFICIAL_CLOSE"
BENCHMARK_SYMBOL = "NIFTY50"                 # the symbol `sc_benchmark_closes` holds the NIFTY 50 closes under
NIFTY_SYMBOLS = {"NIFTY", "NIFTY50"}         # the instrument symbols that are the NIFTY 50 index (spaces ignored)


def band_k(parameters: dict[str, Any] | None) -> float:
    """The ATR multiplier a strategy runs with (the same reading as `rps.build_observation`)."""
    return float((parameters or {}).get("rps_atr_multiplier", rps_engine.ATR_MULTIPLIER) or rps_engine.ATR_MULTIPLIER)


def band_anchor(parameters: dict[str, Any] | None) -> str:
    """Where the band's centre comes from: the daily bar (today's behaviour) or NSE's official close."""
    value = str((parameters or {}).get("band_anchor") or DAILY_BAR).upper()
    return value if value in {DAILY_BAR, OFFICIAL_CLOSE} else DAILY_BAR


def is_nifty_50(instrument) -> bool:
    return str(getattr(instrument, "symbol", "") or "").replace(" ", "").upper() in NIFTY_SYMBOLS


def official_close_from_benchmark(session_date: date, prior_day: date):
    """(close, source text) of the NIFTY 50 for `prior_day` from `sc_benchmark_closes`, or None when there is no row.

    The table is the scorecard's: it is filled from a broker session's daily bars and topped up from NSE's own daily index
    file, and each row says which in `source`. The source text goes into the offset alert so the owner can see it.
    """
    from apps.scorecard.models import ScBenchmarkClose

    row = ScBenchmarkClose.objects.filter(symbol=BENCHMARK_SYMBOL, date=prior_day).first()
    if row is None or not row.close or row.close <= 0:
        return None
    return float(row.close), str(row.source or "")


# ------------------------------------------------------------------------------------------------ stores
@dataclass
class BandRecord:
    """A band held in memory: the same fields as the `SessionBand` row, for the replay."""

    session_date: date
    band_id: str
    k: float
    prior_session_date: date
    prior_close: float
    atr14: float
    support: float
    resistance: float
    computed_at: datetime
    stale: bool
    prior_close_source: str = "DAILY_BAR"
    put_wall: Optional[float] = None
    call_wall: Optional[float] = None
    walls_observed_at: Optional[datetime] = None
    pk: Optional[int] = None


class MemoryBandStore:
    """Bands of one replay run. A replay trades one instrument, so rows are keyed by session and multiplier only."""

    def __init__(self):
        self.rows: list[BandRecord] = []

    def latest(self, instrument, session_date, k, source=None):
        matching = [row for row in self.rows if row.session_date == session_date and row.k == k
                    and (source is None or row.prior_close_source == source)]
        return max(matching, key=lambda row: row.computed_at) if matching else None

    def create(self, instrument, **fields):
        row = BandRecord(**fields)
        self.rows.append(row)
        return row


class DjangoBandStore:
    def latest(self, instrument, session_date, k, source=None):
        from apps.strategies.models import SessionBand

        rows = SessionBand.objects.filter(instrument=instrument, session_date=session_date, k=k)
        if source is not None:
            rows = rows.filter(prior_close_source=source)
        return rows.order_by("-computed_at", "-pk").first()

    def create(self, instrument, **fields):
        from apps.strategies.models import SessionBand

        # Two workers can build the same band at once; the unique key lets the second one read the first one's row.
        row, _ = SessionBand.objects.get_or_create(
            instrument=instrument, session_date=fields["session_date"], k=fields["k"], band_id=fields["band_id"],
            defaults={key: value for key, value in fields.items() if key not in {"session_date", "k", "band_id"}},
        )
        return row


# ---------------------------------------------------------------------------------------------- the band
def _band_fields(features, session_date: date, k: float):
    """The band numbers for `session_date`, or None when the daily history cannot give one.

    The cut and the validity rules are the ones in `rps.build_observation`, so a band exists exactly when an
    observation would.
    """
    if features is None or getattr(features, "empty", True):
        return None
    history = features[features.index.date < session_date]
    if history.empty:
        return None
    feature = history.iloc[-1]
    atr = rps_engine._number(feature["atr14"])
    close = rps_engine._number(feature["close"])
    if not all(np.isfinite([atr, close])) or atr <= 0:
        return None
    from .gate_runtime import nse_calendar

    cutoff = history.index[-1].date()
    return {
        "session_date": session_date,
        "band_id": band_engine.BandContext(session_date, close, atr, k).band_id,
        "k": k,
        "prior_session_date": cutoff,
        "prior_close": close,
        "prior_close_source": "DAILY_BAR",
        "atr14": atr,
        "support": close - k * atr,
        "resistance": close + k * atr,
        "stale": cutoff != nse_calendar().previous_trading_day(session_date),
    }


def _anchor_to_official(fields, session_date: date, k: float, lookup):
    """The band fields centred on the previous trading day's official close, plus the alerts to raise.

    ATR14 stays from the daily features. When the official close is missing (or cannot be read) the daily bar's band is
    kept and the alert says so. The offset against the daily bar's close is only measured when both are the same day.
    """
    from .gate_runtime import nse_calendar

    prior_day = nse_calendar().previous_trading_day(session_date)
    error = None
    try:
        found = lookup(session_date, prior_day)
    except Exception as exc:  # noqa: BLE001 -- a table that cannot be read is a missing close, never a failed band
        found, error = None, f"{type(exc).__name__}: {exc}"
    close = None if not found else found[0]
    if close is None or not np.isfinite(float(close)) or float(close) <= 0:
        return fields, [("OFFICIAL_CLOSE_MISSING", {
            "expected_date": prior_day.isoformat(), "daily_bar_close": fields["prior_close"], "error": error,
        })]
    close, source = float(close), str(found[1] or "")
    alerts = []
    max_offset = band_engine.DEFAULT_CONFIG.max_anchor_offset_pts
    if fields["prior_session_date"] == prior_day:
        offset = abs(close - fields["prior_close"])
        if offset > max_offset:
            alerts.append(("ANCHOR_OFFSET", {
                "official_close": close, "official_close_source": source, "daily_bar_close": fields["prior_close"],
                "offset_pts": offset, "max_offset_pts": max_offset, "prior_session_date": prior_day.isoformat(),
            }))
    atr = fields["atr14"]
    anchored = {
        **fields, "prior_close": close, "prior_close_source": OFFICIAL_CLOSE,
        "support": close - k * atr, "resistance": close + k * atr,
        "band_id": band_engine.BandContext(session_date, close, atr, k).band_id,
    }
    return anchored, alerts


def _audit_anchor_alert(instrument, kind: str, data: dict) -> None:
    """One `BAND_ANCHOR` audit event per kind, instrument and session (an offset alert also per band). Never raises."""
    from apps.audit.models import AuditEvent

    suffix = data.get("band_id") if kind == "ANCHOR_OFFSET" else ""
    try:
        AuditEvent.objects.get_or_create(
            idempotency_key=f"band-anchor:{kind}:{getattr(instrument, 'pk', None)}:{data['session_date']}:{suffix}",
            defaults={
                "event_type": "BAND_ANCHOR", "actor": "system:band-anchor", "aggregate_type": "Instrument",
                "aggregate_id": str(getattr(instrument, "pk", "")),
                "data": {"reason": kind, "instrument": str(instrument), **data},
            },
        )
    except Exception:  # noqa: BLE001 -- an alert is advisory, like BAND_STALE
        logger.warning("BAND_ANCHOR alert %s could not be written", kind, exc_info=True)


def current_band(instrument, session_date: date, *, features, k: float, now: datetime, store=None,
                 anchor: str = DAILY_BAR, official_close=None, on_alert=None):
    """The band for (instrument, session, k): the stored one if its id still matches, else a new one. None if no band.

    `anchor` "OFFICIAL_CLOSE" centres the band on the previous trading day's official close (NIFTY 50 only; `official_close`
    is the lookup `(session_date, prior_day) -> (close, source) | None`, by default the scorecard's benchmark table).
    Any other instrument, and the default "DAILY_BAR", keep the daily bar's close. Alerts go to `on_alert(kind, data)`,
    which on the database store defaults to an audit event; they are raised when a band is stored, not on every read.
    """
    fields = _band_fields(features, session_date, k)
    if fields is None:
        return None
    alerts = []
    if anchor == OFFICIAL_CLOSE and (official_close is not None or is_nifty_50(instrument)):
        fields, alerts = _anchor_to_official(fields, session_date, k, official_close or official_close_from_benchmark)
    store = store if store is not None else DjangoBandStore()
    # Bands are kept apart by where their centre came from, so two strategies with different anchors on one instrument
    # each find their own latest band and never make the other one roll.
    latest = store.latest(instrument, session_date, k, source=fields["prior_close_source"])
    if latest is not None and latest.band_id == fields["band_id"]:
        return latest
    band = store.create(instrument, computed_at=now, **fields)
    emit = on_alert or (partial(_audit_anchor_alert, instrument) if isinstance(store, DjangoBandStore) else None)
    for kind, data in alerts:
        if emit is not None:
            emit(kind, {**data, "session_date": session_date.isoformat(), "band_id": band.band_id})
    return band


def fill_walls(band, chain_rows, spot: float, *, observed_at: datetime | None = None,
               top_k: int = rps_engine.OI_TOP_K):
    """Record the OI walls from the session's first chain read. Never overwrites them; an empty chain is not a read."""
    if band is None or band.walls_observed_at is not None or not chain_rows:
        return band
    put_wall = rps_engine.weighted_oi_wall(chain_rows, "P", spot, top_k=top_k)
    call_wall = rps_engine.weighted_oi_wall(chain_rows, "C", spot, top_k=top_k)
    if put_wall is not None and call_wall is not None and put_wall >= call_wall:
        put_wall = call_wall = None   # the same inversion rule as the observation
    if observed_at is None:
        from django.utils import timezone

        observed_at = timezone.now()
    band.put_wall, band.call_wall, band.walls_observed_at = put_wall, call_wall, observed_at
    if hasattr(band, "save"):
        band.save(update_fields=["put_wall", "call_wall", "walls_observed_at"])
    return band


def to_context(band) -> band_engine.BandContext:
    """The engine's band object. `computed_at` is converted to IST, which the engine compares directly."""
    computed_at = band.computed_at
    if computed_at is not None and computed_at.tzinfo is not None:
        computed_at = computed_at.astimezone(IST)
    return band_engine.BandContext(
        session=band.session_date, prior_close=band.prior_close, atr14=band.atr14, k=band.k,
        put_wall=band.put_wall, call_wall=band.call_wall, source=band.prior_close_source, computed_at=computed_at,
    )


def stored_band(instrument, session_date: date, k: float, band_id: Optional[str]):
    """The stored band row with this id, or None. The entry gate reads it for the walls and the stale flag."""
    if not band_id:
        return None
    from apps.strategies.models import SessionBand

    return SessionBand.objects.filter(
        instrument=instrument, session_date=session_date, k=k, band_id=band_id,
    ).order_by("-computed_at", "-pk").first()


def entry_band_context(instrument, band_id: Optional[str], k: float) -> Optional[band_engine.BandContext]:
    """The band a trade was opened in, read by id, for the exit. None when the id is empty or unreadable.

    The stored row is the source (it has the walls and the exact numbers). If it is gone, the id itself holds what the
    exit needs: `YYYYMMDD:prior_close:atr14` (two decimals), so an open trade never loses its band. Never raises: a band
    that cannot be read means no band exit, never a failed exit.
    """
    if not band_id:
        return None
    try:
        session = datetime.strptime(str(band_id).split(":")[0], "%Y%m%d").date()
    except ValueError:
        return None
    try:
        row = stored_band(instrument, session, k, band_id)
        if row is not None:
            return to_context(row)
    except Exception:  # noqa: BLE001 -- see the docstring
        logger.warning("Entry band %s could not be read from the store", band_id, exc_info=True)
    try:
        _, close, atr = str(band_id).split(":")
        return band_engine.BandContext(session, float(close), float(atr), k)
    except ValueError:
        return None


def live_band(instance, session_date: date, features, *, spot=None, chain_rows=None):
    """The stored band for a live strategy on this bar; also records the walls when a chain was read.

    This only records and reports: it never decides anything. A failure here must not stop an entry or an exit, so it
    is logged and the caller carries on with the band computed in the observation, as before the band was stored.
    """
    from django.db import transaction
    from django.utils import timezone

    try:
        with transaction.atomic():
            now = timezone.now()
            band = current_band(instance.instrument, session_date, features=features,
                                k=band_k(instance.parameters), now=now, anchor=band_anchor(instance.parameters))
            if band is not None and chain_rows and spot is not None:
                fill_walls(band, chain_rows, float(spot), observed_at=now,
                           top_k=int((instance.parameters or {}).get("rps_oi_top_k", rps_engine.OI_TOP_K)
                                     or rps_engine.OI_TOP_K))
            return band
    except Exception:  # noqa: BLE001 -- the band is a record; see the docstring
        logger.warning("Session band unavailable for instance %s on %s", getattr(instance, "pk", None),
                       session_date, exc_info=True)
        return None


# ----------------------------------------------------------------------------------------- freshness job
def _option_instances():
    from apps.strategies.models import StrategyInstance
    from apps.strategies.option_templates import AUTO_OPTION_STRATEGY_KEY, OPTION_TEMPLATES

    return StrategyInstance.objects.filter(
        enabled=True, definition__key__in=[*OPTION_TEMPLATES, AUTO_OPTION_STRATEGY_KEY],
    ).select_related("instrument", "portfolio__gateway_session", "definition").order_by("pk")


def _default_loader(instance, now):
    from apps.strategies import option_execution as execution

    return execution._feature_history(
        instance.instrument, now, execution.session_provider(getattr(instance.portfolio, "gateway_session", None)),
    )


def refresh_session_bands(now: datetime, *, load_features=None) -> int:
    """Build today's band for every instrument that has an enabled option strategy. Returns how many were built."""
    load_features = load_features or _default_loader
    session_date = now.astimezone(IST).date()
    built, seen = 0, set()
    for instance in _option_instances():
        k, anchor = band_k(instance.parameters), band_anchor(instance.parameters)
        key = (instance.instrument_id, k, anchor)
        if key in seen:
            continue
        seen.add(key)
        existing = DjangoBandStore().latest(instance.instrument, session_date, k, source=anchor)
        if existing is not None:
            continue
        try:
            features = load_features(instance, now)
        except Exception:  # noqa: BLE001 -- the 09:16 check reports a band that could not be built
            logger.warning("Daily features unavailable for %s", instance.instrument, exc_info=True)
            continue
        before = _stored_count(instance.instrument, session_date, k)
        if current_band(instance.instrument, session_date, features=features, k=k, now=now, anchor=anchor) is not None:
            built += int(_stored_count(instance.instrument, session_date, k) > before)
    return built


def _stored_count(instrument, session_date: date, k: float) -> int:
    from apps.strategies.models import SessionBand

    return SessionBand.objects.filter(instrument=instrument, session_date=session_date, k=k).count()


def check_session_bands(now: datetime) -> int:
    """Raise `BAND_STALE` for every enabled option strategy whose band for today is missing or stale.

    An alert only: nothing is blocked. One alert per strategy per session. Returns how many were written.
    """
    from apps.audit.models import AuditEvent

    session_date = now.astimezone(IST).date()
    written = 0
    for instance in _option_instances():
        band = DjangoBandStore().latest(instance.instrument, session_date, band_k(instance.parameters))
        if band is not None and not band.stale:
            continue
        reason = "MISSING" if band is None else "STALE"
        try:
            _, created = AuditEvent.objects.get_or_create(
                idempotency_key=f"band-stale:{instance.pk}:{session_date.isoformat()}",
                defaults={
                    "event_type": "BAND_STALE", "actor": "system:band-freshness",
                    "aggregate_type": "StrategyInstance", "aggregate_id": str(instance.pk),
                    "data": {
                        "instance_name": instance.name, "instrument": str(instance.instrument),
                        "session_date": session_date.isoformat(), "reason": reason,
                        "band_id": getattr(band, "band_id", None),
                        "prior_session_date": band.prior_session_date.isoformat() if band else None,
                    },
                },
            )
        except Exception:  # noqa: BLE001 -- an alert is advisory, like the exit-gate alert
            logger.warning("BAND_STALE alert could not be written for %s", instance.pk, exc_info=True)
            continue
        written += int(created)
    return written


def run_freshness(now: datetime, *, load_features=None) -> dict[str, Any]:
    """What the once-a-minute task does: build at 09:00 IST, check at 09:16 IST, on trading days only."""
    from .gate_runtime import nse_calendar

    local = now.astimezone(IST)
    if not nse_calendar().is_trading_day(local.date()):
        return {"action": "NOT_A_TRADING_DAY"}
    if REFRESH_FROM <= local.time() < CHECK_FROM:
        return {"action": "REFRESHED", "built": refresh_session_bands(now, load_features=load_features)}
    if CHECK_FROM <= local.time() < CHECK_UNTIL:
        return {"action": "CHECKED", "alerts": check_session_bands(now)}
    return {"action": "IDLE"}
