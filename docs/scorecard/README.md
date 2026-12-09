# Strategy Scorecard: operator guide

TRADING → **Strategy Scorecard**. It covers every terminal strategy instance and each of the 14 Strategy Engine strategies, in PAPER and LIVE separately. Measures come from what the engine actually did; nothing is estimated or simulated.

Spec: `scorecard.md`. Changes against the analyst's notebook: `CHANGES.md`. Integration facts: `INTEGRATION_NOTES.md`.

## How it runs

- Worker `celery-scorecard` (queue `scorecard`, one process).
- Beat `scorecard-tick` every 5 minutes on NSE trading days:
  - In session: a P&L snapshot per strategy. Open legs are marked at the executable bid / ask; Strategy Engine positions use the engine's own marks.
  - After the close: the close snapshot. It retries for 20 minutes while quotes are stale, then uses the last traded price (`SETTLEMENT`).
  - 30 minutes after the close: the scoring run (once per day).
- Beat `scorecard-calendar-sync` every 6 hours: rebuilds the NSE calendar from IBKR trading hours, the stored NSE holiday list and `NSE_TRADING_HOLIDAYS`. Manual edits are kept.
- `SCORECARD_ENABLED=false` switches the schedule off.

## Commands

```
python manage.py scorecard run [--as-of YYYY-MM-DD] [--instance legacy:7]   # re-run; replaces that date's result (audit kept)
python manage.py scorecard record [--close]                                # one snapshot now
python manage.py scorecard calendar-sync
python manage.py scorecard self-test                                       # the analyst's maths check
```

## Settings (screen → Admin, or `POST /api/v1/scorecard/settings/`)

`risk_free` (per currency, INR 0.053), `min_days_cagr` 350, `min_days_any` 90, `min_returns` 60, `min_weeks_tail` 40, `min_trades` 20, `stale_mark_seconds` 900, `close_retry_minutes` 20, `eod_delay_minutes` 30, `reconcile_tolerance` 1.0. Every change is audited.

**Capital:** Admin → Capital per strategy (it takes effect from the chosen date and is never back-applied). Without a configured value, the daily sync records:
- terminal strategies: their `allocated_capital`;
- Strategy Engine strategies: the engine budget min(NLV, ₹6 lakh).

## Reading the screen

- A grey value with `*` means there isn't enough data to rate it; hover for the status and the rule.
- Colours: green Healthy, amber Look closer, red Red flag.
- Data tier: 1 = recorded marks every day; 2 = closed trades only (drawdown understated); 3 = backfilled ledger + screenshots.
- For the first weeks most measures say "Insufficient data". CAGR needs 350 days and Sharpe needs 60 daily returns. This is correct behaviour.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Capital not configured" | Set capital in Admin |
| "Close snapshot missing" | The worker was down or the gateway unreachable at the close; run `scorecard record --close`, then re-run the date |
| "Unreconciled" | Recorded realised P&L differs from the engine's books; check the strategy's fills on Orders & Activity, then re-run |
| Many STALE marks | The gateway session gave no fresh quotes for the open legs (delayed data, or no permission) |
| "Next year's NSE holiday calendar is missing" (December) | Wait for the calendar feed, or add the holidays in Admin → NSE trading calendar |

## Weekly CAGR

Weekly CAGR, NIFTY 50 comparison, alpha / beta, CAGR by starting capital and the legs table per strategy: sidebar **Weekly CAGR** (`/weekly-cagr`). It reads the scorecard's results; see `WEEKLY_CAGR_ALPHA.md`.
