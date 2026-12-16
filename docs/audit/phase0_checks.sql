-- Phase 0 real-data checks. READ-ONLY: SELECT statements only, nothing here writes.
-- Run against the deployed platform database (the Backend's DB, which also holds the FinFlock broker's prefixed tables):
--   psql "$DATABASE_URL" -f docs/audit/phase0_checks.sql > phase0_output.txt
-- Before running, replace ffb_PREFIX_ with the broker session's table prefix. List the prefixes with:
--   SELECT tablename FROM pg_tables WHERE tablename LIKE 'ffb\_%paperfill';
-- Paste the output into "Phase 0 results" in weekly_CAGR_and_broker_fix_plan.md. Do not paste secrets.

\echo '== 1a. Calendar: 25 Dec 2026 and every holiday row from today on'
SELECT date, is_trading_day, kind, name, source, conflict
FROM nse_trading_calendar
WHERE date = DATE '2026-12-25' OR (date >= CURRENT_DATE AND kind = 'HOLIDAY')
ORDER BY date;

\echo '== 1b. Calendar: rows per year and holidays per year (2027 missing = Phase 1 must load it)'
SELECT EXTRACT(YEAR FROM date)::int AS year, COUNT(*) AS rows,
       COUNT(*) FILTER (WHERE kind = 'HOLIDAY') AS holidays,
       COUNT(*) FILTER (WHERE is_trading_day) AS trading_days
FROM nse_trading_calendar GROUP BY 1 ORDER BY 1;

\echo '== 3a. C4: NSE trading days since the first scored day with no NIFTY close'
WITH first_day AS (SELECT MIN(date) AS d FROM sc_daily_equity)
SELECT c.date
FROM nse_trading_calendar c, first_day f
WHERE c.is_trading_day AND c.date >= f.d AND c.date < CURRENT_DATE
  AND NOT EXISTS (SELECT 1 FROM sc_benchmark_closes b WHERE b.date = c.date)
ORDER BY c.date;

\echo '== 3b. Benchmark closes stored (symbol, count, first, last)'
SELECT symbol, COUNT(*) AS closes, MIN(date) AS first_close, MAX(date) AS last_close
FROM sc_benchmark_closes GROUP BY symbol;

\echo '== 3c. C3: benchmark sync attempts by status, and those that said "not available"'
SELECT status, COUNT(*) AS attempts,
       COUNT(*) FILTER (WHERE error ILIKE '%not available%') AS not_available
FROM sc_benchmark_syncs GROUP BY status ORDER BY status;
SELECT started_at, trigger, status, stored, first_date, last_date, LEFT(error, 120) AS error
FROM sc_benchmark_syncs ORDER BY started_at DESC LIMIT 20;

\echo '== 4. C8: carried-forward days per strategy (distinct dates, all runs)'
SELECT instance_key, mode, COUNT(DISTINCT date) AS days,
       COUNT(DISTINCT date) FILTER (WHERE carried_forward) AS carried_forward_days
FROM sc_daily_equity GROUP BY instance_key, mode ORDER BY instance_key;

\echo '== 4b. Scorecard results on holidays (C2: must be none on a holiday)'
SELECT run.as_of, r.instance_key, run.status, c.name AS holiday
FROM sc_results r
JOIN sc_runs run ON run.id = r.run_id
JOIN nse_trading_calendar c ON c.date = run.as_of AND NOT c.is_trading_day
ORDER BY run.as_of DESC LIMIT 20;

-- Section 6 needs the broker prefix. Replace ffb_PREFIX_ first.

\echo '== 6a. B1: fills on a non-trading day (kind TRADE) per the calendar'
SELECT f.executed_at AT TIME ZONE 'Asia/Kolkata' AS executed_ist, f.kind, f.side, f.quantity, f.price, c.name AS calendar_says
FROM ffb_PREFIX_gateway_service_paperfill f
JOIN nse_trading_calendar c ON c.date = (f.executed_at AT TIME ZONE 'Asia/Kolkata')::date AND NOT c.is_trading_day
ORDER BY f.executed_at DESC LIMIT 50;

\echo '== 6b. B4: MIS positions open right now, and MIS API fills at or after 15:20 IST'
SELECT conid, product, kind, quantity, updated_at AT TIME ZONE 'Asia/Kolkata' AS updated_ist
FROM ffb_PREFIX_gateway_service_paperposition WHERE product = 'MIS' AND quantity <> 0;
SELECT f.executed_at AT TIME ZONE 'Asia/Kolkata' AS executed_ist, o.origin, f.kind, f.side, f.quantity
FROM ffb_PREFIX_gateway_service_paperfill f JOIN ffb_PREFIX_gateway_service_paperorder o ON o.id = f.order_id
WHERE o.product = 'MIS' AND o.origin = 'API'
  AND (f.executed_at AT TIME ZONE 'Asia/Kolkata')::time >= TIME '15:20'
ORDER BY f.executed_at DESC LIMIT 50;

\echo '== 6c. B3: expiry settlements stamped after the contract expiry date'
SELECT f.executed_at AT TIME ZONE 'Asia/Kolkata' AS executed_ist, p.expiry, p.kind, f.price,
       (f.executed_at AT TIME ZONE 'Asia/Kolkata')::date - p.expiry AS days_late
FROM ffb_PREFIX_gateway_service_paperfill f
JOIN ffb_PREFIX_gateway_service_paperposition p ON p.conid = f.conid
WHERE f.kind = 'EXPIRY' AND p.expiry IS NOT NULL
ORDER BY days_late DESC, f.executed_at DESC LIMIT 50;

\echo '== 6d. B12: SQUARE_OFF orders whose fill is labelled TRADE'
SELECT COUNT(*) AS square_off_fills_labelled_trade
FROM ffb_PREFIX_gateway_service_paperfill f JOIN ffb_PREFIX_gateway_service_paperorder o ON o.id = f.order_id
WHERE o.origin = 'SQUARE_OFF' AND f.kind = 'TRADE';

\echo '== 6e. B2/B8: account margin source and funds'
SELECT account_id, cash, position_margin, margin_source, realised_pnl, charges_total, trading_day
FROM ffb_PREFIX_gateway_service_paperaccount;

\echo '== 6f. B7/B9/B8: rejection and event evidence is in logs, not the DB; see the shell checks in the plan file'
