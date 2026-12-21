-- Overnight plan, Phase 0 real-data checks. READ-ONLY: SELECT statements only, nothing here writes.
-- Run on the deployed platform database (it also holds the FinFlock broker children's prefixed tables):
--   psql "$DATABASE_URL" -f docs/audit/overnight_phase0_checks.sql > overnight_phase0_output.txt
-- Replace ffb_PREFIX_ with a broker child's table prefix (one run per child). List them with:
--   SELECT tablename FROM pg_tables WHERE tablename LIKE 'ffb\_%gatewayevent';
-- Paste the output under "Phase 0 results" in OVERNIGHT_FIX_PLAN.md. No secrets in the output.
-- Check 1 (O12, urgent) is not SQL: see the shell command at the bottom.

\echo '== O1. Enabled instances on a daily timeframe (pick out the option ones)'
SELECT i.id, i.name, d.key AS definition, i.timeframe, i.state, i.enabled
FROM strategies_strategyinstance i JOIN strategies_strategydefinition d ON d.id = i.definition_id
WHERE i.enabled AND i.timeframe = '1d'  -- option templates: RPS_OPTIONS_AUTO_SELECTOR, CASH_SECURED_PUT, ... (apps/strategies/option_templates.py)
ORDER BY i.id;

\echo '== O1. Evaluations refused with ENTRY_WINDOW_CLOSED, last 30 days, per instance and timeframe'
SELECT i.id, i.name, i.timeframe, COUNT(*) AS refused_runs, MIN(r.started_at) AS first_seen, MAX(r.started_at) AS last_seen
FROM strategies_strategyrun r JOIN strategies_strategyinstance i ON i.id = r.strategy_instance_id
WHERE r.started_at >= now() - interval '30 days'
  AND r.context_snapshot -> 'bar' -> 'option_context' ->> 'status' = 'ENTRY_WINDOW_CLOSED'
GROUP BY 1, 2, 3 ORDER BY refused_runs DESC;

\echo '== O2a. Option jobs still WAITING_FOR_INPUT whose bar is from an earlier IST session than today'
SELECT j.id, j.strategy_instance_id, j.market_bar_id, j.event_time, b.window_start, b.window_end, j.created_at, j.updated_at
FROM market_streams_strategyevaluationjob j JOIN market_streams_marketbar b ON b.id = j.bar_id
WHERE j.status = 'WAITING_FOR_INPUT' AND j.error_details ->> 'input_kind' = 'OPTION_QUOTES'
  AND (b.window_start AT TIME ZONE 'Asia/Kolkata')::date < (now() AT TIME ZONE 'Asia/Kolkata')::date
ORDER BY j.created_at;
-- If the filter on error_details finds nothing but waiting jobs exist, list them without it:
SELECT status, COUNT(*) FROM market_streams_strategyevaluationjob WHERE status = 'WAITING_FOR_INPUT' GROUP BY 1;

\echo '== O2b. Jobs that completed in the last 30 days after the session of their bar had ended (entry resumed late)'
SELECT j.strategy_instance_id, COUNT(*) AS late_completed_jobs,
       COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM strategies_strategysignal s WHERE s.run_id = j.strategy_run_id AND s.signal_type = 'ENTER_OPTIONS')) AS with_entry_signal
FROM market_streams_strategyevaluationjob j JOIN market_streams_marketbar b ON b.id = j.bar_id
WHERE j.status = 'COMPLETED' AND j.completed_at >= now() - interval '30 days'
  AND (j.completed_at AT TIME ZONE 'Asia/Kolkata')::date > (b.window_start AT TIME ZONE 'Asia/Kolkata')::date
  AND b.interval <> '1d'  -- daily bars finish the next morning by design
GROUP BY 1 ORDER BY 2 DESC;

\echo '== O3. KITE subscriptions with consumers: latest data time (last_primary_event_at / last_event_at)'
SELECT s.id, s.instrument_id, s.timeframe, s.state, s.active_provider, s.consumer_count,
       s.last_primary_event_at, s.last_event_at, now() - s.last_primary_event_at AS age
FROM market_streams_marketdatasubscription s
WHERE s.active_provider = 'KITE' AND s.consumer_count > 0 ORDER BY s.last_primary_event_at NULLS FIRST;

\echo '== O3. Zerodha sessions: status, commands_enabled'
SELECT id, display_name, mode, status, commands_enabled, child_container_name
FROM broker_gateway_brokergatewaysession WHERE broker = 'ZERODHA' AND status <> 'DELETED';

\echo '== O4. Calendar rows with session_close = 15:40, by source and kind'
SELECT source, kind, COUNT(*) AS rows, MIN(date) AS first_day, MAX(date) AS last_day
FROM nse_trading_calendar WHERE session_close = TIME '15:40' GROUP BY 1, 2 ORDER BY 1, 2;
SELECT COUNT(*) FILTER (WHERE source = 'MANUAL') AS manual_rows_with_1540,
       COUNT(*) FILTER (WHERE source <> 'MANUAL') AS synced_rows_with_1540
FROM nse_trading_calendar WHERE session_close = TIME '15:40';

\echo '== O8/O9. Instances in ERROR or BLOCKED with a non-zero attributed position'
SELECT i.id, i.name, i.state, i.block_reason, i.enabled, p.instrument_id, p.quantity
FROM strategies_strategyinstance i JOIN strategies_strategyattributedposition p ON p.strategy_instance_id = i.id
WHERE i.state IN ('ERROR', 'BLOCKED', 'PAUSED') AND p.quantity <> 0 ORDER BY i.id;

\echo '== O10. Orders in BROKER_BLOCKED, and automatic rebalance runs still open from an earlier day'
SELECT o.id, o.internal_id, o.status, o.created_at, o.updated_at FROM oms_order o WHERE o.status = 'BROKER_BLOCKED' ORDER BY o.created_at;
SELECT r.id, r.portfolio_id, r.trigger, r.status, r.phase, r.mode, r.created_at
FROM allocation_rebalancerun r
WHERE r.status IN ('EXECUTING', 'CALCULATING')
  AND (r.created_at AT TIME ZONE 'Asia/Kolkata')::date < (now() AT TIME ZONE 'Asia/Kolkata')::date ORDER BY r.created_at;

\echo '== O11. Board engine: OPEN or PENDING positions (O3/O7 context)'
SELECT status, strategy, COUNT(*) FROM se_positions WHERE status NOT IN ('CLOSED', 'EXPIRED', 'CANCELLED') GROUP BY 1, 2;

\echo '== O11. Broker child event table (set the prefix): rows, unacknowledged, rows added in 24 h, oldest'
SELECT COUNT(*) AS total_rows, COUNT(*) FILTER (WHERE NOT acknowledged) AS unacknowledged,
       COUNT(*) FILTER (WHERE created_at >= now() - interval '24 hours') AS added_24h, MIN(created_at) AS oldest
FROM ffb_PREFIX_gateway_service_gatewayevent;
SELECT event_type, COUNT(*) AS rows_24h FROM ffb_PREFIX_gateway_service_gatewayevent
WHERE created_at >= now() - interval '24 hours' GROUP BY 1 ORDER BY 2 DESC;
SELECT pg_size_pretty(pg_total_relation_size('ffb_PREFIX_gateway_service_gatewayevent')) AS table_size;

-- Replay baseline for O2 and O7 (30 days): also run docs/audit/phase2_replay_baseline.sql (same prefix) and save its output.
-- Entries by day in the main engine, for the O2 before/after:
SELECT (o.created_at AT TIME ZONE 'Asia/Kolkata')::date AS day, COUNT(*) AS entry_orders
FROM oms_order o WHERE o.created_at >= now() - interval '30 days' GROUP BY 1 ORDER BY 1;

-- ===== Not SQL: O12 (urgent), run on the host for EVERY running Zerodha child, then recreate any child that lacks 2026-12-25 =====
--   docker ps --format '{{.Names}}' | grep -i broker          # list the children
--   docker exec <child_container_name> printenv NSE_TRADING_HOLIDAYS
-- O5 (market hours only, shared with the M1 check in BROKER_AND_OMS_REVIEW.md): in a Python shell with the child's Kite client,
--   q = kite.quote(["NFO:<ATM symbol>", "NFO:<far OTM symbol>"]); print the timestamp, last_trade_time and datetime.now() for each.
