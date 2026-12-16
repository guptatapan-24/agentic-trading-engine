-- Phase 2 baseline for the funds and margin fixes (B2, B5, B8). READ-ONLY: SELECT statements only.
-- Run on the deployed platform database BEFORE the Phase 2 code is deployed, and again a few trading days after,
-- over the same kind of window. Replace ffb_PREFIX_ with the broker session's table prefix (see phase0_checks.sql).
--   psql "$DATABASE_URL" -f docs/audit/phase2_replay_baseline.sql > phase2_before.txt
-- Paste both outputs under "Phase 2 results" in weekly_CAGR_and_broker_fix_plan.md. No secrets in the output.

\echo '== 1. Orders by outcome and reason (rejections by reason)'
SELECT status, COALESCE(NULLIF(error_code, ''), '-') AS reason, COUNT(*) AS orders
FROM ffb_PREFIX_gateway_service_paperorder
WHERE created_at >= now() - interval '30 days'
GROUP BY 1, 2 ORDER BY orders DESC;

\echo '== 2. Fills (trade count) and net P&L by day'
SELECT (f.executed_at AT TIME ZONE 'Asia/Kolkata')::date AS day, f.kind,
       COUNT(*) AS fills, SUM(f.realised_pnl) AS realised, SUM(f.commission) AS charges,
       SUM(f.realised_pnl) - SUM(f.commission) AS net
FROM ffb_PREFIX_gateway_service_paperfill f
WHERE f.executed_at >= now() - interval '30 days'
GROUP BY 1, 2 ORDER BY 1, 2;

\echo '== 3. Max drawdown of cumulative net realised P&L over the window'
WITH d AS (
  SELECT (executed_at AT TIME ZONE 'Asia/Kolkata')::date AS day, SUM(realised_pnl - commission) AS net
  FROM ffb_PREFIX_gateway_service_paperfill WHERE executed_at >= now() - interval '30 days' GROUP BY 1),
c AS (SELECT day, SUM(net) OVER (ORDER BY day) AS cum FROM d),
p AS (SELECT day, cum, MAX(cum) OVER (ORDER BY day) AS peak FROM c)
SELECT COALESCE(MIN(cum - peak), 0) AS max_drawdown FROM p;

\echo '== 4. B2: open positions that the new rule counts as unrealised loss (futures, short options, MIS stock)'
SELECT p.kind, p.product, COUNT(*) AS positions,
       SUM((p.last_price - p.average_price) * p.quantity) AS unrealised_pnl
FROM ffb_PREFIX_gateway_service_paperposition p
WHERE p.quantity <> 0 AND (p.kind = 'FUT' OR (p.kind = 'OPT' AND p.quantity < 0) OR (p.kind = 'EQ' AND p.product = 'MIS'))
GROUP BY 1, 2;

\echo '== 5. B8: margin source now (fallback = Kite basket margins were down)'
SELECT account_id, cash, position_margin, margin_source FROM ffb_PREFIX_gateway_service_paperaccount;
