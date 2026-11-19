# Strategy Scorecard: integration notes

| Question (spec §1) | Answer in the terminal |
|---|---|
| Instances | `apps.strategies.StrategyInstance`: name, definition, portfolio, instrument, `execution_mode` (PAPER / LIVE), `state`, `allocated_capital` (kept current by the allocation service). Strategy Engine: one record per strategy id (14), with mode taken from its positions (`se_positions.mode`). Keys: `legacy:<id>`, `engine:<sid>`. |
| Capital | `StrategyInstance.allocated_capital` already exists. The scorecard stores a dated history (`sc_capital_history`); a value set on the screen wins over the daily sync. |
| Fills to instance | `OrderIntentAttribution` splits a shared order's fills across instances in proportion to their allocated quantity (`strategies.reporting.attributed_fills`), so a fill can belong to several instances. Fills of intents with no attribution and no instance (manual / broker import) are reported as unattributed. Strategy Engine fills are linked by order ref (`se_fills.order_ref`). |
| P&L panel | `strategies.reporting.strategy_pnl`: weighted-average books over attributed fills; open legs at the market-state reference price. Computed on request; no history is stored, which is why the scorecard records its own snapshots. The scorecard marks open legs at the executable bid / ask (spec 3.3), so its intraday figure can differ slightly from the panel. Realised P&L is identical (same books), which is what reconciliation compares. |
| Existing exports | The analyst's ledger and screen-snapshot formats can be parsed with `core/backfill.py` (tier 3). The golden RPS Test Instance figures reproduce −₹111.24 / ₹227.50 / ₹338.74. |
| Scheduler | Celery beat in `config/settings.py`; worker in `supervisord.conf`. |
| Sidebar | `src/layouts/AppShell.tsx`: TRADING → Strategy Scorecard, after Strategy Engine. Route `/scorecard` (`/trading/scorecard` redirects). |
| Charts | Plotly (lazy-loaded), as the strategy performance page uses. |
| Auth | No role restriction (desk decision for the Strategy Engine, applied here too); every POST is audited with the user name or UNKNOWN and needs an Idempotency-Key. |
| Calendar | New shared table `nse_trading_calendar`. Holiday sources: IBKR trading hours, Finnhub NSE holidays already stored by the Intelligence context poller, `NSE_TRADING_HOLIDAYS`. The NSE circular cannot be fetched automatically; Admin edits cover the gaps. |
