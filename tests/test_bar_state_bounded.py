"""The bounded bar-aggregation state against the operator it replaced.

``LegacyRegistryBars`` below is the previous ``RegistryBars`` body copied
unchanged from bar_aggregation.py (only ``ctx`` is replaced by returned timer
lists). Both are fed the same canonical events, built with the production
``normalize_market_event``/``envelope`` from the 5-second bar payloads the
IBKR gateway emits, through the same event-time watermark rule the job uses
(highest event time minus the 30 s allowed lateness).
"""

import json
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from streaming.flink.jobs.bar_state import BarStateEngine, DictStore, timeframe_seconds
from streaming.flink.jobs.events import envelope
from streaming.flink.jobs.identity import (
    bar_event_key,
    canonical_event_key,
    deterministic_event_id,
    market_bar_id,
    processing_mode,
    raw_event_key,
)
from streaming.flink.jobs.processing import advance_bar_version, aggregate_bars, normalize_market_event


LATENESS_MS = 30_000
IST = timezone(timedelta(hours=5, minutes=30))


class LegacyRegistryBars:
    """Previous operator logic, verbatim apart from timer registration."""

    def __init__(self):
        self.value = None

    def process_element(self, value, requirements):
        timers = []
        outputs = []
        source_event=json.loads(value);tick={**source_event["payload"],
            "_envelope_event_id":source_event["event_id"],
            "_correlation_id":source_event.get("correlation_id")}
        stored=json.loads(self.value or "{}")
        stamp=int(datetime.fromisoformat(tick["event_time"].replace("Z","+00:00")).timestamp())
        for identity_hash,encoded in requirements:
            requirement=json.loads(encoded)
            if requirement["instrument_id"]!=str(tick["instrument_id"]):continue
            if tick.get("event_kind")=="BAR" and tick.get("timeframe")==requirement["timeframe"] and tick.get("is_final",True):
                bar_id=market_bar_id(tick["instrument_id"],requirement["timeframe"],tick["window_start"])
                bar={"bar_id":bar_id,"instrument_id":str(tick["instrument_id"]),"interval":requirement["timeframe"],
                    "window_start":tick["window_start"],"window_end":tick["window_end"],"open":tick["open"],"high":tick["high"],
                    "low":tick["low"],"close":tick["close"],"volume":tick.get("volume","0"),"source_event_count":1,
                    "provider":tick.get("provider",""),"provider_generation":tick.get("provider_generation") or "",
                    "source":tick.get("source",""),
                    "market_data_type":tick.get("market_data_type","LIVE"),
                    "received_at":tick.get("received_at"),
                    "version":1,"is_final":True,"processing_mode":processing_mode(tick.get("processing_mode"))}
                key=f"direct:{identity_hash}:{bar['window_start']}:{bar['processing_mode']}"
                bucket=stored.get(key,{"version":0,"fingerprint":""})
                bucket,version=advance_bar_version(bucket,bar)
                if version is None:
                    continue
                stored[key]=bucket;bar["version"]=version
                outputs.append(json.dumps(envelope("market.bar","instrument",bar["instrument_id"],bar,
                    bar_event_key(bar_id,bar["version"]),source_event,bar["window_end"]),separators=(",",":")))
                continue
            seconds=timeframe_seconds(requirement["timeframe"]);start=stamp-stamp%seconds
            mode=processing_mode(tick.get("processing_mode"))
            key=f"{identity_hash}:{start}:{mode}";bucket=stored.get(key,{"ticks":[],"version":0,
                "fingerprint":"","timeframe":requirement["timeframe"],"seconds":seconds,"end":start+seconds})
            bucket["ticks"]=[x for x in bucket["ticks"] if x["source_event_id"]!=tick["source_event_id"]]+[tick];stored[key]=bucket
            timers.append((start+seconds)*1000)
        self.value=json.dumps(stored,separators=(",",":"))
        return outputs, timers

    def on_timer(self, timestamp):
        outputs = []
        stored=json.loads(self.value or "{}")
        for key,bucket in list(stored.items()):
            if bucket.get("end") is None or bucket["end"]*1000!=timestamp:continue
            bars=aggregate_bars(bucket["ticks"],bucket["timeframe"],bucket["seconds"],final=True)
            if bars:
                bar=bars[0];bucket,version=advance_bar_version(bucket,bar)
                if version is None:
                    continue
                bar["version"]=version;bar["is_final"]=True
                causal_tick=max(bucket["ticks"],key=lambda item:(item["event_time"],item["source_event_id"]))
                causal_event_id=causal_tick.get("_envelope_event_id") or deterministic_event_id(
                    "market.canonical",
                    canonical_event_key(raw_event_key(causal_tick),causal_tick["instrument_id"]),
                )
                source_event={"event_id":causal_event_id,
                    "correlation_id":causal_tick.get("_correlation_id"),"payload":causal_tick}
                outputs.append(json.dumps(envelope("market.bar","instrument",bar["instrument_id"],bar,
                    bar_event_key(bar["bar_id"],bar["version"]),source_event,bar["window_end"]),separators=(",",":")))
            stored[key]=bucket
        self.value=json.dumps(stored,separators=(",",":"))
        return outputs


def gateway_bar(instrument_id, conid, start, price, rng, generation="gen-1", mode="LIVE", source="ibkr"):
    """The payload shape IBApiAdapter._market_payload emits for a 5 s bar."""
    subscription_key = f"session-1:{instrument_id}:5m"
    move = Decimal(rng.choice(["0", "0.05", "-0.05", "0.10", "-0.10", "0.5", "-0.5"]))
    open_ = price
    close = max(Decimal("0.05"), price + move)
    high = max(open_, close) + Decimal(rng.choice(["0", "0.05", "0.00"]))
    low = min(open_, close) - Decimal(rng.choice(["0", "0.05", "0.00"]))
    low = max(low, Decimal("0.05"))
    end = start + timedelta(seconds=5)
    return {
        "source_event_id": f"{conid}:{subscription_key}:5s:{start.isoformat()}:{generation}",
        "subscription_key": subscription_key, "instrument_id": instrument_id, "conid": conid,
        "symbol": f"SYM{instrument_id}", "exchange": "NSE", "currency": "INR", "event_kind": "BAR",
        "timeframe": "5s", "event_time": start.isoformat(), "window_start": start.isoformat(),
        "window_end": end.isoformat(), "open": str(open_), "high": str(high), "low": str(low),
        "close": str(close), "volume": str(rng.choice([0, 25, 50, 75, 150])), "is_final": True,
        "source": source, "provider": "IBKR", "provider_generation": generation,
        "market_data_type": "LIVE", "received_at": end.isoformat(), "delay_seconds": 0,
        "processing_mode": mode,
    }, close


def canonical_event(raw):
    """What market_normalization emits for a registered instrument."""
    canonical = normalize_market_event(raw, {})
    stable_key = canonical_event_key(raw_event_key(raw), canonical["instrument_id"])
    incoming = {"event_id": "raw-" + raw["source_event_id"], "payload": raw}
    return json.dumps(envelope("market.canonical", "instrument", canonical["instrument_id"], canonical,
                               stable_key, incoming, canonical["event_time"]), separators=(",", ":"))


def requirement(identity_hash, instrument_id, timeframe):
    return identity_hash, json.dumps({"identity_hash": identity_hash, "input_type": "BAR",
                                      "instrument_id": str(instrument_id), "timeframe": timeframe},
                                     separators=(",", ":"))


def strip_volatile(output):
    value = json.loads(output)
    value.pop("produced_at")
    return value


class Harness:
    """Runs legacy and bounded operators side by side on one keyed stream."""

    def __init__(self, retention_ms=15 * 60 * 1000, with_legacy=True):
        self.legacy = LegacyRegistryBars() if with_legacy else None
        self.engine = BarStateEngine(DictStore(), DictStore(), DictStore(), retention_ms)
        self.legacy_timers = set()
        self.event_timers = set()
        self.processing_timers = set()
        self.watermark = -(2 ** 63)
        self.max_event_ms = None
        self.legacy_out = []
        self.new_out = []

    def feed(self, value, requirements, now_ms):
        event_ms = int(datetime.fromisoformat(json.loads(value)["payload"]["event_time"]).timestamp() * 1000)
        if self.legacy is not None:
            outputs, timers = self.legacy.process_element(value, requirements)
            self.legacy_out += outputs
            self.legacy_timers.update(timers)
        outputs, event_timers, processing_timers = self.engine.on_event(json.loads(value), [
            (identity, json.loads(encoded)) for identity, encoded in requirements], now_ms)
        self.new_out += outputs
        self.event_timers.update(event_timers)
        self.processing_timers.update(processing_timers)
        self.max_event_ms = event_ms if self.max_event_ms is None else max(self.max_event_ms, event_ms)
        self.advance(self.max_event_ms - LATENESS_MS - 1, now_ms)

    def advance(self, watermark, now_ms):
        self.watermark = max(self.watermark, watermark)
        for timestamp in sorted(t for t in self.legacy_timers if t <= self.watermark):
            self.legacy_timers.discard(timestamp)
            if self.legacy is not None:
                self.legacy_out += self.legacy.on_timer(timestamp)
        for timestamp in sorted(t for t in self.event_timers if t <= self.watermark):
            self.event_timers.discard(timestamp)
            outputs, processing_timers = self.engine.on_event_timer(timestamp, now_ms)
            self.new_out += outputs
            self.processing_timers.update(processing_timers)
        for timestamp in sorted(t for t in self.processing_timers if t <= now_ms):
            self.processing_timers.discard(timestamp)
            self.engine.on_processing_timer(timestamp)

    def new_state_bytes(self):
        return sum(len(k) + len(v) for store in (self.engine.open_buckets, self.engine.tick_emitted,
                                                  self.engine.direct_emitted) for k, v in store.items())

    def legacy_state_bytes(self):
        return len(self.legacy.value or "") if self.legacy is not None else 0


def run_week(harness, session_minutes):
    """Seven trading days: resume at 09:15 IST, 5 s bars for two instruments
    (spot with 5m and 1d inputs, an option leg with a 5m input), pause at the
    end of the session, nothing overnight. Includes out-of-order arrivals and
    a restart replay of the last ~2 minutes every 1,500 steps."""
    rng = random.Random(20261110)
    spot = requirement("a" * 64, 101, "5m")
    daily = requirement("b" * 64, 101, "1d")
    option = requirement("c" * 64, 202, "5m")
    prices = {101: Decimal("24350.00"), 202: Decimal("118.40")}
    day_sizes = []
    first_day = datetime(2026, 11, 2, 9, 15, tzinfo=IST)
    for day in range(7):
        session_start = first_day + timedelta(days=day)
        active = [spot, daily, option]
        replay = []
        for step in range(int(session_minutes * 60 / 5)):
            start = (session_start + timedelta(seconds=5 * step)).astimezone(timezone.utc)
            now_ms = int((start + timedelta(seconds=6)).timestamp() * 1000)
            batch = []
            for instrument_id, conid in ((101, 9001), (202, 9002)):
                raw, prices[instrument_id] = gateway_bar(instrument_id, conid, start, prices[instrument_id], rng)
                batch.append(canonical_event(raw))
            if step % 97 == 13:
                batch.reverse()
            for value in batch:
                harness.feed(value, active, now_ms)
            replay.extend(batch)
            if step % 1500 == 1499:
                for value in replay[-48:]:
                    harness.feed(value, active, now_ms)
        # Pause: requirements removed; the day's remaining windows still close.
        close_ms = int((session_start + timedelta(minutes=session_minutes + 5)).timestamp() * 1000)
        harness.advance(close_ms, close_ms)
        harness.advance(close_ms, close_ms + 17 * 3600 * 1000)
        day_sizes.append((harness.new_state_bytes(), harness.legacy_state_bytes()))
    return day_sizes


def test_bounded_bars_match_the_old_operator_over_a_paused_and_resumed_week():
    harness = Harness()
    day_sizes = run_week(harness, session_minutes=20)
    assert len(harness.new_out) > 7 * 3 * 2
    assert [strip_volatile(x) for x in harness.new_out] == [strip_volatile(x) for x in harness.legacy_out]
    legacy_sizes = [size for _, size in day_sizes]
    assert legacy_sizes[-1] > 6 * legacy_sizes[0]


def test_full_length_week_keeps_state_flat():
    harness = Harness(with_legacy=False)
    day_sizes = [size for size, _ in run_week(harness, session_minutes=375)]
    # 75 five-minute bars per instrument per day, plus a daily bar for each day
    # whose UTC window closed (the last day's closes after the final event).
    assert len(harness.new_out) == 7 * 75 * 2 + 6
    # Only retired-window summaries accumulate (well under 1 KB per bar).
    assert day_sizes[-1] - day_sizes[0] < 6 * 151 * 300
    assert max(day_sizes) < 400_000, day_sizes


def test_late_event_after_finalization_still_corrects_the_bar():
    rng = random.Random(7)
    harness = Harness()
    spot = requirement("d" * 64, 101, "5m")
    start = datetime(2026, 11, 2, 3, 45, tzinfo=timezone.utc)
    held_back = None
    price = Decimal("100.00")
    for step in range(120):
        raw, price = gateway_bar(101, 9001, start + timedelta(seconds=5 * step), price, rng)
        value = canonical_event(raw)
        now_ms = int((start + timedelta(seconds=5 * step + 6)).timestamp() * 1000)
        if step == 50:
            held_back = value
            continue
        harness.feed(value, [spot], now_ms)
    # Arrives after its window was finalized but inside the retention period.
    harness.feed(held_back, [spot], now_ms + 1000)
    harness.advance(harness.max_event_ms, now_ms + 2000)
    versions = [json.loads(x)["payload"]["version"] for x in harness.new_out]
    assert 2 in versions
    assert [strip_volatile(x) for x in harness.new_out] == [strip_volatile(x) for x in harness.legacy_out]


def test_retired_window_is_never_re_emitted_by_a_replay():
    rng = random.Random(11)
    harness = Harness(retention_ms=60_000)
    spot = requirement("e" * 64, 101, "5m")
    start = datetime(2026, 11, 2, 3, 45, tzinfo=timezone.utc)
    values = []
    price = Decimal("100.00")
    for step in range(180):
        raw, price = gateway_bar(101, 9001, start + timedelta(seconds=5 * step), price, rng)
        values.append(canonical_event(raw))
        harness.feed(values[-1], [spot], int((start + timedelta(seconds=5 * step + 6)).timestamp() * 1000))
    later_ms = int((start + timedelta(hours=2)).timestamp() * 1000)
    harness.advance(harness.max_event_ms, later_ms)
    assert harness.engine.tick_emitted.items(), "finalized windows should have retired"
    emitted_before = len(harness.new_out)
    for value in values[:60]:
        harness.new_out += harness.engine.on_event(json.loads(value), [(spot[0], json.loads(spot[1]))], later_ms)[0]
    assert len(harness.new_out) == emitted_before
    assert harness.engine.dropped_late_events == 60


def test_warm_up_history_resent_on_every_resume_is_suppressed_like_before():
    harness = Harness()
    daily = requirement("f" * 64, 101, "1d")
    history = []
    for day in range(30):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc) + timedelta(days=day)
        raw = {
            "source_event_id": f"9001:session-1:101:1d:1d:{start.isoformat()}:gen-1",
            "subscription_key": "session-1:101:1d", "instrument_id": 101, "conid": 9001,
            "symbol": "SYM101", "event_kind": "BAR", "timeframe": "1d", "event_time": start.isoformat(),
            "window_start": start.isoformat(), "window_end": (start + timedelta(days=1)).isoformat(),
            "open": "100", "high": "110", "low": "95", "close": str(100 + day), "volume": "1000",
            "is_final": True, "source": "ibkr_historical", "provider": "IBKR", "provider_generation": "gen-1",
            "market_data_type": "LIVE", "processing_mode": "WARMUP",
        }
        history.append(canonical_event(raw))
    now_ms = int(datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp() * 1000)
    for resume in range(3):
        for value in history:
            harness.feed(value, [daily], now_ms + resume * 86_400_000)
    assert len(harness.new_out) == 30
    assert [strip_volatile(x) for x in harness.new_out] == [strip_volatile(x) for x in harness.legacy_out]
