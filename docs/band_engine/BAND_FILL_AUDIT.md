# ATR band: exit audit and the fill basis

Phase 7 of `ATR_BAND_INTEGRATION_PLAN.md`. Reporting only. No exit decision, no order and no broker behaviour changes, and there is no switch.

## Why

Trade 2 of the report was stopped on a mark: cost to close 45.70 at mid against a credit of 40.35, a 5.35-point loss. The four exit orders then filled for a net debit of 44.90, a 4.55-point loss. The ledger showed the first number, the P&L showed the second, and nothing put them side by side.

## Which gap is it (Phase 0.4)

The plan asks whether the 0.80-point gap is a timing gap (the book moved between the bar and the fill) or a fill-model gap (the paper broker fills at a price the gate never saw). The recorded numbers:

| Basis | Cost to close | Loss against the 40.35 credit |
|---|---|---|
| Mid at the 10:00 IST bar (the gate's mark) | 45.70 | 5.35 |
| Bid/ask at the same bar (`cost_to_close_exec`) | 46.75 | 6.40 |
| What the four limit orders filled at | 44.90 | 4.55 |

The paper broker did not fill worse than the gate's basis; it filled better than both, by 0.80 against mid and 1.85 against bid/ask. A fill model that is too harsh would show the opposite sign. So `_execute_market` was **not changed**. What the code shows:

- Orders reach the broker about a minute after the bar (created 04:31:04 and 04:31:12 for a 04:30 bar) and are first looked at on a quote received after the order became eligible; the quote seen at acceptance is never used (`paper.py`, `_process`).
- On a PAPER session the gate accepts quotes up to 930 s old (`gate_runtime.exit_config`), so its mark can be older than the book the order meets.
- A limit order is a marketable limit: it walks the opposite side of the book up to the limit. Only a quote with **no** depth falls back to last price ± `FINFLOCK_FALLBACK_SLIPPAGE_BPS` (5 bps). The Kite REST quote carries depth; the WebSocket packet carries it only in full mode (184 bytes). A quote without depth never uses the best bid or ask, which is what step 1 of the plan would change. Nothing seen so far shows that happening to options in PAPER.

This rests on one exit. The order's `limit_price` and the book at 10:00 to 10:01 are not in the API, so it is a conclusion from the numbers, not a proof. Someone with database access should run the 0.4 queries in `docs/audit/atr_band_phase0_checks.sql`. If they show fills at last price ± 5 bps on legs that had a bid and ask, step 1 becomes necessary and is a separate change with the broker suite and the `apply_execution` benchmark.

## Exit audit (ledger)

Every ledger row with decision `EXITED` gets `exit_audit` (`reporting._exit_audit`), computed with `band_engine.exit_audit`:

| Field | Meaning |
|---|---|
| `mark_loss` | cost to close at mid (from the exit gate's metrics) less the entry credit, in points |
| `fill_loss` | net debit of the exit fills less the entry credit |
| `fill_vs_mark` | net debit less the mid cost; negative means the fills beat the mark |
| `booked_rs` | `-(fill_loss) x units - fees_rs`: the exit's result in rupees after the exit orders' own charges. Entry charges are not in it |
| `units`, `fees_rs`, `fill_debit`, `cost_to_close_mid`, `entry_credit` | the inputs |

The debit is the sum over the exit orders of `+average fill price` for a buy and `-` for a sell. Units are the strategy's attributed quantity of the fills, and the charges are the strategy's share of each fill's commission, split as `apply_execution` splits them. Orders on a row are the ones created after the exit decision and before the next trade decision (the same attachment the ledger already used).

When something is not recorded the field is `{"unavailable": "<why>"}`, never an estimate: no exit check on the row, a stale-quote exit with no metrics, a soft exit (no gate figures), no orders, an order not filled yet, buys and sells that do not pair up (a leg's order is not attached), two orders on one leg, or different quantities across legs. A row that has an audit also gets one line in `reason_details` ("Exit fills: debit ... against ... at mid ...").

`orders` entries gain `attributed_quantity` and `commission` (additive).

Known limit: the attribution of orders to ledger rows can be wrong where other strategies in the same portfolio trade the same contracts (Phase 0.4, "ledger order attribution", inferred and not proven). The audit uses only orders attributed to this instance, but a mis-attached order would show as an unpaired or odd result, not as a silent right one.

## "If closed now" on the fill basis (gate metrics)

`gate_runtime.exec_locked_profit_rs` adds `locked_profit_exec_rs` to the exit gate's metrics, in `evaluate_exit_with_band`, on every bar that has fresh quotes:

```
(entry credit - cost to close at ask/bid) x units - charges of the four closing orders
```

Shorts are bought at the ask, longs sold at the bid. The charges are the broker's own calculator with the day's rates (`apps.backtest.replay.charges.DatedCharges`: Rs 20 brokerage per order, STT on the sold legs, exchange fee, GST, stamp). It differs from the vendored `locked_profit_after_close_rs`, which is left as it was: that one values the close at mid and takes off a flat Rs 36 and half a point per leg. The new figure is shown on hold rows ("if closed at bid/ask, after charges"). It is absent when the gate had no fresh quotes, and if the charges cannot be computed it is omitted with a log warning: a reporting figure never touches an exit.

On the 18 exits of the stand-in Options Lab run (real market data to 4 Nov 2026), `locked_profit_exec_rs` was **higher** than the vendored figure on all 18, by Rs 16 to 111 (mean Rs 69). That is the fee assumption, not the price: the vendored figure takes off Rs 36 plus half a point (Rs 32.50 on 65 units) on each of four legs, Rs 274; the real charges on four NIFTY option orders come to roughly Rs 100 to 145 (checked by hand on one condor: Rs 143), which more than pays for the one point the bid/ask basis costs on the structure. The two figures are not interchangeable; the new one is the closer to what the account would book.

## Not verified here

- The exit audit on the real 17 Dec exit: the fills and their order attribution are not reachable from here. Fixture only (below).
- Step 1 (broker) was not done; see above.
