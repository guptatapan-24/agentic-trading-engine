import json
import os
from datetime import datetime
from pyflink.common import Duration, Time, Types, WatermarkStrategy
from pyflink.common.watermark_strategy import TimestampAssigner
from pyflink.datastream import TimeDomain
from pyflink.datastream.functions import KeyedBroadcastProcessFunction
from pyflink.datastream.state import MapStateDescriptor, StateTtlConfig
from jobs.bar_state import DEFAULT_LATE_RETENTION_MS, BarStateEngine
from jobs.runtime import environment, sink, source

REQUIREMENTS=MapStateDescriptor("active-bar-inputs-v1",Types.STRING(),Types.STRING())


class EnvelopeTimestamp(TimestampAssigner):
    def extract_timestamp(self,value,record_timestamp):
        payload=json.loads(value)["payload"]
        return int(datetime.fromisoformat(payload["event_time"].replace("Z","+00:00")).timestamp()*1000)


class RegistryBars(KeyedBroadcastProcessFunction):
    """Thin Flink wrapper; the logic and its bounded state live in jobs.bar_state."""

    def open(self,runtime_context):
        open_buckets=runtime_context.get_map_state(
            MapStateDescriptor("open-bar-windows-v1",Types.STRING(),Types.STRING()))
        retired=MapStateDescriptor("retired-bar-windows-v1",Types.STRING(),Types.STRING())
        # Only needed while a retired window can still be replayed from Kafka.
        retired.enable_time_to_live(StateTtlConfig.new_builder(
            Time.days(int(os.getenv("BAR_RETIRED_WINDOW_TTL_DAYS","8")))).build())
        direct=MapStateDescriptor("direct-bar-versions-v1",Types.STRING(),Types.STRING())
        self.engine=BarStateEngine(
            open_buckets,runtime_context.get_map_state(retired),runtime_context.get_map_state(direct),
            int(os.getenv("BAR_LATE_EVENT_RETENTION_MS",str(DEFAULT_LATE_RETENTION_MS))))

    def process_broadcast_element(self,value,ctx):
        event=json.loads(value);payload=event.get("payload",{});state=ctx.get_broadcast_state(REQUIREMENTS)
        for identity_hash in payload.get("removed_requirement_hashes",[]):state.remove(identity_hash)
        for requirement in payload.get("requirements",[]):
            if requirement.get("input_type")!="BAR":continue
            item={**requirement,"instrument_id":str(payload["instrument_id"]),"timeframe":payload["timeframe"]}
            state.put(requirement["identity_hash"],json.dumps(item,separators=(",",":")))

    def process_element(self,value,ctx):
        requirements=[(identity_hash,json.loads(encoded))
            for identity_hash,encoded in ctx.get_broadcast_state(REQUIREMENTS).items()]
        timers=ctx.timer_service()
        outputs,event_timers,processing_timers=self.engine.on_event(
            json.loads(value),requirements,timers.current_processing_time())
        for timestamp in event_timers:timers.register_event_time_timer(timestamp)
        for timestamp in processing_timers:timers.register_processing_time_timer(timestamp)
        yield from outputs

    def on_timer(self,timestamp,ctx):
        timers=ctx.timer_service()
        if ctx.time_domain()==TimeDomain.PROCESSING_TIME:
            self.engine.on_processing_timer(timestamp)
            return
        outputs,processing_timers=self.engine.on_event_timer(timestamp,timers.current_processing_time())
        for when in processing_timers:timers.register_processing_time_timer(when)
        yield from outputs


JOB_NAME = "bar-aggregation-v2"


def build(env):
    """Attach this stage to ``env``. No environment(), no execute() -- so the
    stage can share one job graph with the rest of the market pipeline."""
    lateness_seconds=int(os.getenv("ALLOWED_LATENESS_SECONDS","30"))
    idle_seconds=int(os.getenv("SOURCE_IDLE_TIMEOUT_SECONDS","15"))
    ticks=source(env,"market.canonical.v1","bar-aggregation-v2").assign_timestamps_and_watermarks(
        WatermarkStrategy.for_bounded_out_of_orderness(Duration.of_seconds(lateness_seconds))
        .with_idleness(Duration.of_seconds(idle_seconds))
        .with_timestamp_assigner(EnvelopeTimestamp())).key_by(
        lambda value:str(json.loads(value)["payload"]["instrument_id"]))
    # The broadcast registry is finite between strategy lifecycle changes. If
    # it remains watermark-active at MIN_VALUE, the connected operator's
    # watermark can never advance and live bar event-time timers never fire.
    registry=source(env,"strategy.inputs.v1","bar-registry-v1",starting_offsets="earliest").assign_timestamps_and_watermarks(
        WatermarkStrategy.no_watermarks().with_idleness(Duration.of_seconds(idle_seconds))).broadcast(REQUIREMENTS)
    bars=ticks.connect(registry).process(RegistryBars(),output_type=Types.STRING()).uid("registry-bars-v3")
    sink(bars,"market.bars.v1","bar-sink-v2")


def main():
    env = environment(JOB_NAME)
    build(env)
    env.execute(JOB_NAME)


if __name__=="__main__":main()
