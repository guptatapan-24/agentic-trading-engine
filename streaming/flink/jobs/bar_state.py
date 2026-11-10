"""Bounded keyed state for the bar-aggregation stage.

The previous operator kept every input event of every window it had ever seen
in one JSON ``ValueState`` per instrument and rewrote that whole blob on every
event. Live input is a 5-second bar per instrument (~4,500 a day), so the blob
grew by megabytes per day, every event cost more than the last, and once the
snapshot passed the JobManager's in-memory checkpoint limit every checkpoint
failed ("Asynchronous task checkpoint failed") and the job restart-looped.

This module keeps the same outputs with bounded state:

* An open window is an incremental aggregate (first/last/high/low/volume/count
  plus the digests of the input ids already counted) instead of a list of
  every input event. The emitted bar is byte-for-byte what
  ``processing.aggregate_bars`` produced from the full list.
* A finalized window keeps its aggregate for ``late_retention_ms`` of
  processing time after the last event that touched it, so late events still
  produce the same corrected version as before. After that only a tiny
  ``{version, fingerprint}`` summary is kept, so a replayed event can never
  re-emit an already-published bar under the same identity with different
  content (the backend rejects that as a conflicting market fact).
* Direct (already-final, same-timeframe) bars keep only that summary, exactly
  as before.

It has no PyFlink dependency: the stores only need ``get``/``put``/``remove``/
``contains``/``items`` (PyFlink ``MapState`` and ``dict`` both qualify through
``DictStore``), so the production logic can be exercised directly in tests.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

try:
    from .events import envelope
    from .identity import (
        bar_event_key,
        canonical_event_key,
        deterministic_event_id,
        market_bar_id,
        processing_mode,
        raw_event_key,
    )
    from .processing import advance_bar_version, utc
except ImportError:
    from jobs.events import envelope
    from jobs.identity import (
        bar_event_key,
        canonical_event_key,
        deterministic_event_id,
        market_bar_id,
        processing_mode,
        raw_event_key,
    )
    from jobs.processing import advance_bar_version, utc


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DEFAULT_LATE_RETENTION_MS = 15 * 60 * 1000


def _dumps(value):
    return json.dumps(value, separators=(",", ":"))


class DictStore:
    """``MapState``-shaped wrapper over a dict (tests and local tools)."""

    def __init__(self, data=None):
        self.data = data if data is not None else {}

    def get(self, key):
        return self.data.get(key)

    def put(self, key, value):
        self.data[key] = value

    def remove(self, key):
        self.data.pop(key, None)

    def contains(self, key):
        return key in self.data

    def items(self):
        return list(self.data.items())


def timeframe_seconds(value):
    value = str(value).strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if len(value) < 2 or value[-1] not in units or not value[:-1].isdigit():
        raise ValueError(f"Unsupported timeframe {value}")
    seconds = int(value[:-1]) * units[value[-1]]
    if seconds <= 0:
        raise ValueError("Timeframe must be positive")
    return seconds


def _micros(value):
    return (utc(value) - EPOCH) // timedelta(microseconds=1)


def _sort_key(tick):
    # Same order as processing.aggregate_bars: (utc(event_time), source_event_id).
    return [_micros(tick["event_time"]), str(tick["source_event_id"])]


def _causal_key(tick):
    # Same order as the old on_timer causal pick: (event_time, source_event_id).
    return [tick["event_time"], tick["source_event_id"]]


def _id_digest(tick):
    return hashlib.sha256(str(tick["source_event_id"]).encode()).hexdigest()[:24]


def new_tick_bucket(timeframe, seconds, start):
    return {
        "timeframe": timeframe, "seconds": seconds, "start": start, "end": start + seconds,
        "version": 0, "fingerprint": "", "ids": [], "count": 0,
        "first": None, "first_key": None, "last": None, "last_key": None,
        "causal": None, "causal_key": None,
        "high": None, "high_key": None, "low": None, "low_key": None,
        "volume": None, "finalized": False, "touched_ms": 0,
    }


def merge_tick(bucket, tick):
    """Fold one input event into an open-window aggregate.

    Returns False when the event's ``source_event_id`` is already counted;
    the old list replaced such an event with itself, which for a replay is the
    same content and therefore the same bar.
    """
    digest = _id_digest(tick)
    if digest in bucket["ids"]:
        return False
    key = _sort_key(tick)
    if bucket["first_key"] is None or key < bucket["first_key"]:
        bucket["first"], bucket["first_key"] = tick, key
    if bucket["last_key"] is None or key > bucket["last_key"]:
        bucket["last"], bucket["last_key"] = tick, key
    causal = _causal_key(tick)
    if bucket["causal_key"] is None or causal > bucket["causal_key"]:
        bucket["causal"], bucket["causal_key"] = tick, causal
    high = Decimal(str(tick.get("high", tick["price"])))
    low = Decimal(str(tick.get("low", tick["price"])))
    # max()/min() over the sorted list keep the earliest of equal values,
    # which matters for the string form ("100.0" vs "100.00").
    if bucket["high"] is None or high > Decimal(bucket["high"]) or (
        high == Decimal(bucket["high"]) and key < bucket["high_key"]
    ):
        bucket["high"], bucket["high_key"] = str(high), key
    if bucket["low"] is None or low < Decimal(bucket["low"]) or (
        low == Decimal(bucket["low"]) and key < bucket["low_key"]
    ):
        bucket["low"], bucket["low_key"] = str(low), key
    volume = Decimal(str(tick.get("volume", 0)))
    # sum() starts from the int 0, so the first term keeps its own exponent.
    bucket["volume"] = str((Decimal(bucket["volume"]) if bucket["volume"] is not None else 0) + volume)
    bucket["ids"].append(digest)
    bucket["count"] += 1
    return True


def bucket_bar(bucket, mode, final=True):
    """The dict ``processing.aggregate_bars`` returned for the same inputs."""
    first, last = bucket["first"], bucket["last"]
    instrument_id = str(first["instrument_id"])
    start = datetime.fromtimestamp(bucket["start"], tz=timezone.utc)
    seconds = bucket["seconds"]
    interval = bucket["timeframe"]
    return {
        "bar_id": market_bar_id(instrument_id, interval, start.isoformat()),
        "instrument_id": instrument_id, "interval": interval,
        "window_start": start.isoformat(),
        "window_end": datetime.fromtimestamp(start.timestamp() + seconds, tz=timezone.utc).isoformat(),
        "open": str(Decimal(str(first.get("open", first["price"])))),
        "high": str(Decimal(bucket["high"])), "low": str(Decimal(bucket["low"])),
        "close": str(Decimal(str(last.get("close", last["price"])))),
        "volume": str(Decimal(bucket["volume"])),
        "source_event_count": bucket["count"], "version": 1,
        "provider": last.get("provider", ""),
        "provider_generation": last.get("provider_generation") or "",
        "source": last.get("source", ""),
        "market_data_type": last.get("market_data_type", "LIVE"),
        "received_at": last.get("received_at"),
        "is_final": final, "processing_mode": mode,
    }


class BarStateEngine:
    """The bar-aggregation operator's logic over three keyed map stores.

    ``open_buckets``: key -> JSON open/recent window aggregate.
    ``tick_emitted``: key -> JSON ``{version, fingerprint}`` of a retired window.
    ``direct_emitted``: key -> JSON ``{version, fingerprint}`` of a direct bar.
    """

    def __init__(self, open_buckets, tick_emitted, direct_emitted, late_retention_ms=DEFAULT_LATE_RETENTION_MS):
        self.open_buckets = open_buckets
        self.tick_emitted = tick_emitted
        self.direct_emitted = direct_emitted
        self.late_retention_ms = max(1, int(late_retention_ms))
        self.dropped_late_events = 0

    def on_event(self, source_event, requirements, now_ms):
        """Process one canonical event.

        Returns ``(outputs, event_time_timers, processing_time_timers)``.
        """
        tick = {**source_event["payload"], "_envelope_event_id": source_event["event_id"],
                "_correlation_id": source_event.get("correlation_id")}
        stamp = int(datetime.fromisoformat(tick["event_time"].replace("Z", "+00:00")).timestamp())
        outputs, event_timers, processing_timers = [], [], []
        for identity_hash, requirement in requirements:
            if requirement["instrument_id"] != str(tick["instrument_id"]):
                continue
            if tick.get("event_kind") == "BAR" and tick.get("timeframe") == requirement["timeframe"] and tick.get("is_final", True):
                output = self._direct_bar(identity_hash, requirement, tick, source_event)
                if output is not None:
                    outputs.append(output)
                continue
            seconds = timeframe_seconds(requirement["timeframe"])
            start = stamp - stamp % seconds
            mode = processing_mode(tick.get("processing_mode"))
            key = f"{identity_hash}:{start}:{mode}"
            encoded = self.open_buckets.get(key)
            if encoded is None and self.tick_emitted.contains(key):
                # The window was published and retired long ago; the old
                # operator would only have re-derived the same bar from it.
                self.dropped_late_events += 1
                continue
            bucket = json.loads(encoded) if encoded else new_tick_bucket(requirement["timeframe"], seconds, start)
            if merge_tick(bucket, tick):
                bucket["touched_ms"] = int(now_ms)
                self.open_buckets.put(key, _dumps(bucket))
                if bucket["finalized"]:
                    processing_timers.append(int(now_ms) + self.late_retention_ms)
            event_timers.append((start + seconds) * 1000)
        return outputs, event_timers, processing_timers

    def _direct_bar(self, identity_hash, requirement, tick, source_event):
        bar_id = market_bar_id(tick["instrument_id"], requirement["timeframe"], tick["window_start"])
        bar = {"bar_id": bar_id, "instrument_id": str(tick["instrument_id"]), "interval": requirement["timeframe"],
               "window_start": tick["window_start"], "window_end": tick["window_end"], "open": tick["open"],
               "high": tick["high"], "low": tick["low"], "close": tick["close"], "volume": tick.get("volume", "0"),
               "source_event_count": 1, "provider": tick.get("provider", ""),
               "provider_generation": tick.get("provider_generation") or "", "source": tick.get("source", ""),
               "market_data_type": tick.get("market_data_type", "LIVE"), "received_at": tick.get("received_at"),
               "version": 1, "is_final": True, "processing_mode": processing_mode(tick.get("processing_mode"))}
        key = f"direct:{identity_hash}:{bar['window_start']}:{bar['processing_mode']}"
        encoded = self.direct_emitted.get(key)
        bucket = json.loads(encoded) if encoded else {"version": 0, "fingerprint": ""}
        bucket, version = advance_bar_version(bucket, bar)
        if version is None:
            return None
        self.direct_emitted.put(key, _dumps(bucket))
        bar["version"] = version
        return _dumps(envelope("market.bar", "instrument", bar["instrument_id"], bar,
                               bar_event_key(bar_id, bar["version"]), source_event, bar["window_end"]))

    def on_event_timer(self, timestamp, now_ms):
        """Finalize windows ending at ``timestamp``.

        Returns ``(outputs, processing_time_timers)``.
        """
        outputs, processing_timers = [], []
        for key, encoded in list(self.open_buckets.items()):
            bucket = json.loads(encoded)
            if bucket["end"] * 1000 != timestamp:
                continue
            mode = key.rsplit(":", 1)[1]
            bar = bucket_bar(bucket, mode, final=True)
            bucket, version = advance_bar_version(bucket, bar)
            if not bucket["finalized"]:
                bucket["finalized"] = True
                bucket["touched_ms"] = max(int(bucket.get("touched_ms") or 0), int(now_ms))
                processing_timers.append(bucket["touched_ms"] + self.late_retention_ms)
            self.open_buckets.put(key, _dumps(bucket))
            if version is None:
                continue
            bar["version"] = version
            bar["is_final"] = True
            causal_tick = bucket["causal"]
            causal_event_id = causal_tick.get("_envelope_event_id") or deterministic_event_id(
                "market.canonical",
                canonical_event_key(raw_event_key(causal_tick), causal_tick["instrument_id"]),
            )
            source_event = {"event_id": causal_event_id,
                            "correlation_id": causal_tick.get("_correlation_id"), "payload": causal_tick}
            outputs.append(_dumps(envelope("market.bar", "instrument", bar["instrument_id"], bar,
                                           bar_event_key(bar["bar_id"], bar["version"]), source_event,
                                           bar["window_end"])))
        return outputs, processing_timers

    def on_processing_timer(self, timestamp):
        """Retire finalized windows untouched for ``late_retention_ms``."""
        retired = 0
        for key, encoded in list(self.open_buckets.items()):
            bucket = json.loads(encoded)
            if not bucket["finalized"]:
                continue
            if int(bucket.get("touched_ms") or 0) + self.late_retention_ms > int(timestamp):
                continue
            self.tick_emitted.put(key, _dumps({"version": bucket["version"], "fingerprint": bucket["fingerprint"]}))
            self.open_buckets.remove(key)
            retired += 1
        return retired
