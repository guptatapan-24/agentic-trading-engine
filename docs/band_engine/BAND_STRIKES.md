# ATR band: band-anchored condor strikes and A3_BANDFIT on the shorts

Phase 5 of `ATR_BAND_INTEGRATION_PLAN.md`. **Every switch ships off.** With `band_strike_mode` `TEMPLATE` and `rps_selection_a3_uses_shorts` false, the legs chosen, every factor score and every decision are what they were before. Only the iron condor is placed by the band; no other structure changes in any mode.

## Why

The template puts the condor's shorts two strikes either side of ATM. On 17 Dec 2026 (spot 25,522, band 25,417 to 25,887) that is 25,400 and 25,600: both inside the band, so the first ordinary move out of the middle of the range breaches a short. With `band_strike_mode = "BAND"` the shorts go to 25,050 and 26,000, beyond both edges.

## Placement (`band_strike_mode = "BAND"`)

`option_execution.select_template_legs(key, chains, parameters, *, spot, band=None, decided_at=None)`. `band` is a `band_engine.BandContext` and `decided_at` the decision time (live: the bar's `window_end`; replay: the bar's time). They are read only for an `IRON_CONDOR` in `BAND` mode. In `TEMPLATE` mode the result is the template's, whatever they hold, and the callers do not pass them at all (so the call is exactly the old one).

1. **Inputs.** `trading_days` is `nse_calendar().trading_days_to_expiry(decided_at, expiry)`. `iv` is the mean of the ATM call's and the ATM put's IV (ATM is the nearest priced strike to spot on each right, as `strike_ladder` finds it). The strike step is the smallest gap on the chain's ladder (50 on NIFTY, 100 on the replay fixture), not a constant. The wing is `band_wing_points`, or the template's wing: the gap between the template's short put and long put on this chain's ladder.
2. **Targets.** `band_engine.place_strikes(band, spot, trading_days, iv, wing=wing)`: the shorts sit at or beyond the band edge scaled by the square root of the days left, capped by the implied one-sigma move (`spot × iv × sqrt(days / 252)`), on the grid, never inside the band edge.
3. **Contracts.** Only quotes that pass `_eligible` (price, open interest, volume) are candidates. A target with no eligible contract moves **outward**: lower for the puts, higher for the calls, never inward. The shorts are chosen first, and each long is a wing beyond the short that was actually found, so a short that had to move out brings its wing with it.
4. **No structure.** The function returns `[]` (as it already does for a missing leg) when there is no band, no `decided_at`, no ATM IV on either right, no grid or wing, or no eligible contract outward on any of the four legs. It never falls back to the template: that would trade a structure the strategy was not set up to trade.

The legs keep the template's order and roles (`long_put`, `short_put`, `short_call`, `long_call`), so everything downstream, including the one-contract-per-leg and eligibility checks at the end of the function, is unchanged.

**Which band.** Live: `session_band.entry_band_context` for the `band_id` of the observation that scored the entry (the stored row, else rebuilt from the id). Replay: the session's band record, converted with `session_band.to_context`. The two are the same band, so the same bar gives the same strikes.

**A stale band is not refused here.** Placement uses the band it is given. Refusing a missing, stale or other-session band is the entry gate's job (`BAND_STALE`, Phase 3, `band_gate_*`).

## A3_BANDFIT on the shorts (`rps_selection_a3_uses_shorts`)

`A3_BANDFIT` scores how well the structure's width fits the expected move. Today it uses the wing width, which is one strike on NIFTY, so `(50 / 2) / 462 = 0.05` scores **0 for every standard condor** (the score is zero below 0.5). With the switch on, a condor with both shorts known scores `band_engine.a3_bandfit(short_put, short_call, expected_move)`: half the distance between the shorts over the expected move, through the same piecewise score (0 at 0.5 and 3.5, 1 between 0.8 and 1.5). Shorts at ±250 against a 462-point expected move give 0.54, which scores above 0.

- `StrategyCandidate.short_put_strike` and `short_call_strike` are new optional fields. `runtime.selection_candidate` fills them for a condor from the profile's sorted strikes (the middle two are the shorts). Other structures leave them `None` and keep the wing formula.
- `SelectionConfig.a3_uses_shorts` carries the switch; `calculate_factors(candidate, market, config=None)` reads it. With no config (the only other caller, `strategy_engine/scores_adapter.py`) or the switch off, the score is today's. A condor with a short unknown, or an expected move of 0, keeps the old branch (the latter is `None`, as before).
- A3 has weight 0.10 in TQS, so with the switch on the TQS of a standard condor rises by up to 10 points. Anything reading `rps_tqs_threshold` sees that. It is why this is a switch, and why it is turned on only with the rest in Phase 10.

## Parameters

In `risk_profile_presets.json` `base`, the parameter schema and `COMMON_DEFAULTS`.

| Parameter | Default |
|---|---|
| `band_strike_mode` | `"TEMPLATE"` (`"BAND"` places the condor) |
| `band_wing_points` | `null` (the template's wing) |
| `rps_selection_a3_uses_shorts` | `false` |

An unknown `band_strike_mode` raises `ValueError`; a `band_wing_points` of zero or less raises `ValueError`. Nothing is added to `.env.example`.

## What to watch in Phase 10

- Shorts at or beyond the band are far from the money. With a 50-point wing the credit can be a few points, and `GATE_CREDIT` (credit at least `min_credit_wing_ratio` of the wing) and the cost gates may refuse most of them. If trade count falls by more than 40%, the 40% rule applies; the cheaper fixes are `band_wing_points` or a lower credit ratio, not a looser band.
- The wing is the put side's template wing for both sides.
- Placement and the entry gate's shorts-outside check (`band_gate_shorts_outside`) use the same band, so with both on the shorts check should pass by construction. If it does not, the grid is the cause.
