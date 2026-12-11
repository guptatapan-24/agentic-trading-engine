# Intelligence Layer: Readability Redesign Plan

Status: BUILT on 2026-12-11 (Session 15; see PROGRESS.md). Not committed. Still to do:
- run migration 0011 on deploy
- activate prompt v4 via evals
- run the live check against QCH and real PAPER data (R15)

Written 2026-12-11.

## 0. What this is

The intelligence layer already collects the right data. The problem is that its output is hard to read. A trade report today is four pages of raw keys (`opt.size_multiplier`), UTC timestamps with microseconds, alerts repeated thousands of times and world headlines unrelated to the trade. Neither the operator nor an analyst can quickly answer the basic questions:

- **What happened today?**
- **Why did this trade make money, or lose it?**
- **Why is this strategy doing well or badly over many trades?**
- **Did any of the outside news actually affect the trades?**

This plan **edits the existing intelligence layer**. It does not build a new one. Every change goes into an existing service, prompt, view or page listed below. The learning loop (lessons, experiments, edge monitor, calibration, what-if, weekly) **is kept**. It gets the new "why" data as input and plain-English presentation as output.

### Ground rules

1. **Scope: only the intelligence layer.** `.env.example`, `.env` and `config/settings.py` are not edited.
   - Allowed: `Backend/apps/intelligence/**`, `Backend/tests/intelligence/**`, `Backend/docs/intelligence/**`, `Frontend/src/features/intelligence/**`, `Frontend/docs/intelligence/**`.
   - Not touched: strategy logic, `apps/strategies/**`, option analytics, the execution engine, the rebalancer, orders, broker sessions, market data, or any other app or page.
   - One exception, if needed: shared frontend UI components (`Frontend/src/components/**`) only to *add* a tooltip, and nothing existing is changed.
2. **Edit, don't duplicate.** No second review pipeline and no second report builder. New logic goes into the existing modules.
3. **Code computes, the model only explains.** Every number and every cause comes from deterministic code. DeepSeek only turns those facts into plain sentences, and the existing grounding checker rejects any number it makes up.
4. **Honesty rules stay** (from `FRONTEND_NOTES.md` §3 and `RUNBOOK.md`):
   - Show n and the range next to any statistic.
   - One trade is never proof.
   - "Happened during" is not the same as "caused".
   - Never add money across currencies.
   - Always label whether text is from the AI or from code.
5. **Fail soft.** With the AI off or failing, every page still shows template-written plain-English reasons.

---

## 1. What we found (current state)

These come from three code reviews: backend metrics, the LLM pipeline and the frontend.

### 1.1 Number and data issues
These are reported as already fixed or being fixed. We will only re-check them during testing.

| Symptom on the report | Cause found in code |
|---|---|
| "Open loss is 194% of max risk" while the trade is in profit | `live.py` computes `pct_of_max_loss = mark_pnl / abs(max_loss)` from signed P&L, and alert text is never cleared after the condition ends |
| Iron condor shown as NET DEBIT | Only 3 of 4 legs filled. `episodes.py` never compares the filled legs with the planned structure, and `TradeEpisodeLeg.role` is always empty |
| Max loss ₹774 / max profit ₹2,476 | Copied from the entry-time 4-leg plan (`metrics.py:290-309`) and never recalculated for the legs actually held |
| "Seen 13,598×" | `HEDGE_LEG_UNFILLED` is raised again on every tick, and alerts have no "cleared" state |
| Unrelated world news | `context_view.relevant_news_q` always includes `region=GLOBAL` |
| Same events in two tables | The "scheduled after entry" and "happened while open" windows overlap |
| No legs in the report | `report.py` has no legs section, and an open trade has no evidence pack |
| "No review has been written" | Reviews run only after close, so open trades never have one. Production (`.env.example`) has reviews enabled; only the unused local `.env` has them off |
| Raw UTC timestamps with microseconds | `isoformat()` is used directly in `report.py` and `evidence.py` |
| Entered despite NO_TRADE / TQS below threshold / size ×0 | Engine-side (out of scope here); reported as handled separately |

### 1.2 What is already good and will be reused
- **DeepSeek wiring:** `llm/qch.py` (LiteLLM proxy, `deepseek-v4-pro` / `deepseek-v4-flash`), plus `runner.run_llm` for idempotency, budgets, logging, the circuit breaker and the limiter.
- **Grounding** (`services/grounding.py`): every number in model output must exist in the facts, and citations must be real fact keys.
- **Evidence pack** (`services/evidence.py`), **facts flattening** (`services/facts.py`) and **rule analyzers** (`analyzers/rules.py`).
- **Learning loop:** `learning.py`, `playbook.py`, `suggestions.py`, `counterfactuals.py`, `changepoint.py`, `stats.py`, `weekly.py`.
- **Evals:** `evals/golden/*` and `services/evals.py`.
- **Frontend building blocks:** `TerminalPanel` (collapsible, `defaultOpen`), `TerminalMetric`, `StatusBadge`, `ActivityTimeline`, `DataTable`, `DetailDrawer`, and Plotly / lightweight-charts.

### 1.3 Why it reads badly today
- The trade-review prompt (`prompts.py` v3) asks about decision quality and parameter advice. It never asks for a plain explanation of why the result happened.
- The model receives about 60 raw metric keys, not a ranked list of causes.
- `ReportPage` renders generic `kv`/`table`/`text`/`list` blocks, with every section at the same weight and nothing folded.
- Sessions and Learning are tables full of statistical terms.
- News is listed but never linked to market moves or trade P&L.

---

## 2. The target experience

### 2.1 Trade report: plain story first, technical detail one click away

```
┌──────────────────────────────────────────────────────────┐
│ TEST · Iron Condor · NIFTY50 · PAPER        [OPEN] 4 days │
│ +₹2,156.74 now      ⚠ Incomplete: 3 of 4 legs filled      │
│ "Profitable so far because time decay worked, but the     │
│  trade was entered against the model's advice and is      │
│  missing its downside hedge."         Verdict: Lucky win  │
│                                     [AI-written · checked]│
├──────────────────────────────────────────────────────────┤
│ WHY                                                       │
│ ✓ Time decay added ~₹1,900                                │
│ ✗ Short put never filled, so risk is above plan           │
│ ✗ Entered with quality 21 vs the required 28 (NO TRADE)   │
│ ! NIFTY came within 0.3% of the 26150 call on 8 Dec       │
├──────────────────────────────────────────────────────────┤
│ WHAT TO DO NEXT TIME                                      │
│ • Don't enter when the model says NO TRADE                │
│ • Take profit when giveback passes 25%                    │
├──────────────────────────────────────────────────────────┤
│ P&L now │ Best / worst │ Chance of profit │ Days left     │
│ +₹2,157 │ +₹16,866 / −₹2,189 │ 22% at entry │ 4           │
│ [P&L chart: entry ▲, alerts !, news ◆, peak ★]            │
├──────────────────────────────────────────────────────────┤
│ NEWS THAT MATTERED                                        │
│ ◆ 11 Dec 1:25 PM RBI auction result: NIFTY −0.4% in 30m, │
│   this trade −₹1,200 in that window                       │
├──────────────────────────────────────────────────────────┤
│ ▸ Entry checks (pass/fail, with explanations)             │
│ ▸ Legs & fills                                            │
│ ▸ Timeline (IST, deduplicated, alerts as active→cleared)  │
│ ▸ All market & news context                               │
│ ▸ Your actions (enable/pause log)                         │
│ ▸ Settings & risk profile                                 │
│ ▸ All metrics (technical)                                 │
│ ▸ Provenance & audit                                      │
└──────────────────────────────────────────────────────────┘
```

**The verdict** compares decision quality with the outcome:

| | Good outcome | Bad outcome |
|---|---|---|
| **Good decision** | Good trade | Unlucky loss |
| **Bad decision** | Lucky win | Bad trade |

Open trades get "so far" wording. Trades with too little data get "Not enough information".

### 2.2 Today page: "What happened today?"
This replaces the current Sessions tab, which is tables only:

```
TODAY · Thu 11 Dec 2026                        [Day ▾] [Week]
"Today: 6 trades open, 2 closed. Net −₹4,200. NIFTY rose 0.8%
 and volatility fell. Call-side sellers were hurt by the
 afternoon rally; put-side trades gained."   [AI-written · checked]

 Net P&L │ Winners / losers │ NIFTY │ India VIX-like IV
 −₹4,200 │ 3 / 3            │ +0.8% │ ↓ 0.9 pts

WENT WELL                           WENT BADLY
✓ TEST RPS  +₹225                   ✗ Call Credit Spread −₹6,640
  time decay, price stayed in range   NIFTY rallied through short call
  [open report]                       [open report]

COMMON THREAD
• 3 of 4 losing trades were short calls hurt by the 1–2 PM rally

NEWS THAT MATTERED TODAY
◆ 1:25 PM RBI auction cut-off: NIFTY −0.4% / 30 min; 4 open trades,
  combined −₹2,100 in that window

▸ All strategies today (table)   ▸ All news today   ▸ Technical
```

A weekly version uses the same layout, fed by `weekly.py`.

### 2.3 Live page
- A "What's happening now" sentence for each open trade.
- Only active alerts are shown, written as "active since 10:21". Cleared alerts are folded away.
- The distance to the short strikes is shown as a simple bar.

### 2.4 Learning tab in plain words (all learning features kept)
Each lesson is shown as a sentence with a plain confidence label. The statistics stay visible in a smaller line.

> "This strategy loses more often on RBI announcement days."
> **Looks real** · 14 trades · loss rate 71% (range 45–88%) · [see evidence]

| Internal state | Plain label |
|---|---|
| HYPOTHESIS | Early hint |
| SUPPORTED | Looks real |
| ESTABLISHED | Proven (on later trades) |
| REFUTED / RETIRED | Didn't hold up |

Each view gets a one-line plain description at the top (see §8).

### 2.5 Formatting rules (all intelligence pages and exports)
- **Time:** IST everywhere, for example "8 Dec, 10:21 AM". UTC appears only inside the technical sections.
- **Money:** ₹ with Indian grouping (`formatMoney`), for example ₹1,23,456.78. No bare "INR" suffix.
- **Probabilities and changes:** probabilities as %, for example 22%, not 0.2199669682. Bps becomes % or ₹ in the plain sections.
- **Precision:** no long decimals outside the technical sections.
- **Terms:** every term (POP, RPS, TQS, IV rank, breach…) gets a hover tooltip with a one-line meaning from the glossary.
- **Source label:** AI-written text is labelled `AI-written · checked`, and template text is labelled `Auto-summary`.
- **Downloads:** PDF, HTML and Markdown follow exactly the same order and folding.

---

## 3. Backend changes (edits to existing modules)

### 3.1 Trade "story": ranked reasons with ₹ impact
**Where:** extend `services/facts.py` (it already flattens the evidence pack) and `analyzers/rules.py` (it already produces rule findings). No new pipeline.

Add a `story` group to the facts, computed deterministically:

| Reason code | Helped/Hurt | How it's computed |
|---|---|---|
| `ENTERED_AGAINST_MODEL` | hurt | Decision band NO_TRADE, or TQS/IV margin below 0, or size multiplier 0 at entry |
| `INCOMPLETE_STRUCTURE` | hurt | Filled legs < planned legs (uses the leg roles from the number fixes) |
| `PRICE_NEAR_SHORT_STRIKE` | hurt | Minimum distance to a short strike under X%, from live snapshots |
| `PRICE_BREACHED_SHORT_STRIKE` | hurt | Underlying crossed a short strike |
| `TIME_DECAY` | helped/hurt | P&L attribution: theta part |
| `PRICE_MOVE` | helped/hurt | P&L attribution: delta/gamma part |
| `VOLATILITY_CHANGE` | helped/hurt | P&L attribution: vega part (IV at entry vs now/exit) |
| `SLIPPAGE` | hurt/helped | Existing per-leg slippage bps converted to ₹ |
| `COSTS` | hurt | Commission ₹ and cost as % of credit or risk |
| `GAVE_BACK_PROFIT` | hurt | Peak mark P&L compared with exit/now; flag when giveback passed the soft-exit level |
| `EXIT_TIMING` | helped/hurt | Exit reason, plus what P&L would have been at the rule-based exit point |
| `NEWS_WINDOW_IMPACT` | helped/hurt | From §3.3 |
| `EVENT_DURING_TRADE` | neutral | Relevant scheduled event inside the holding period |
| `QUOTES_STALE` | data | Share of holding time with stale prices (lowers confidence) |

**P&L attribution** is approximate and labelled that way.
- **Method:** step through the stored `EpisodeLiveSnapshot` rows (about every 20 s).
- **IV per snapshot:** live IV is only stored at evaluation time (CLAUDE.md §5). So for each snapshot, back-solve each leg's implied vol in Python from its mark price and the underlying price.
- **Re-pricing:** re-price each leg with Black-Scholes, then assign each step's change to price (delta/gamma), time (theta) and volatility (vega).
- **The leftover:** whatever doesn't fit goes into "other / unexplained", which is shown honestly. The flags `OPTION_PATH_APPROXIMATE` / `PAPER_DELAYED_DATA` lower the confidence.
- **Data used:** only rows the intelligence layer already stores. No new gateway calls (R16).
- **Where it lives:** a helper inside `services/analytics.py` (which already exists). numpy/scipy are imported lazily inside it, as the codebase rule requires. No strategy code is touched.

Each reason has: `code`, `plain_label` (a template sentence), `impact_inr`, `direction` (helped/hurt/neutral), `confidence` (high/approx/low) and `evidence_refs` (fact keys). Reasons are sorted by absolute ₹ impact, and the top 5 are "the story".

The **template sentence** for each code gives the AI-free fallback. For example, `TIME_DECAY` gives "Time decay added about ₹1,900."

### 3.2 Open trades get a story too
**Where:** `services/live.py` and `services/report.py`.

For OPEN episodes, the report builds a "so far" story from live snapshots, the leg marks and the entry snapshot, instead of leaving `pack={}`. That's how open trades get a "why so far". The final frozen evidence is still written only at close, as it is today.

### 3.3 News: relevance and impact
**Where:**
- **Relevance:** `context/tags.py` and `context/poller.py`. Add a DeepSeek relevance step, using the FAST model with batching and caching per item.
- **Selection:** `services/context_view.py`.
- **Storage:** existing context models; add fields `relevance`, `topic` and `impact_json` via a migration inside `apps/intelligence` only.

1. **Relevance tag.** DeepSeek classifies each headline:
   - `relevance`: india_market / nifty_direct / sector / global_risk / not_relevant
   - `topic`: RBI, inflation, rates, FII flows, oil, geopolitics, company, IPO, other
   - `expected_effect`: up / down / volatility / unclear

   Only the item's own title and summary are sent; never operator data. Items tagged `not_relevant` are hidden from the plain sections but kept under "All news".

2. **Market reaction (deterministic, the event study from CLAUDE.md Phase 10/R19).** For each relevant item:
   - **Measures:** the NIFTY abnormal return over +15, +30 and +60 minutes after `published_at`. That is the actual move minus the expected move for that time of day, with the estimation window and n stated. Where a leg mark exists, the option-implied vol change is added.
   - **Data source:** the latest-version LIVE `MarketBar` rows and the underlying price in `EpisodeLiveSnapshot`, read-only, with a statement timeout and `.only()`.
   - **Paper data:** in PAPER the bars run about 15 min behind, so the window is shifted to match and flagged `PAPER_DELAYED_DATA`.
   - **Labels:** `big_reaction`, `small_reaction` or `no_reaction`; `unavailable` when there is no data (R15: never filled in).
3. **Trade link.** For every episode that was open in the reaction window, record the mark P&L change over that window from live snapshots. This becomes the `NEWS_WINDOW_IMPACT` reason.
4. **Wording rule.** Always "during" or "after", never "because of". For example, "NIFTY fell 0.4% in the 30 minutes after this; your trade lost ₹1,200 in that window."
5. **Cross-trade test.** News topics become features for the learning loop (`learning.py` DSL predicates such as `news.topic == RBI`). The existing statistics then test whether a news type really affects a strategy over many trades.

Also in this step:
- Stop the automatic `region=GLOBAL` inclusion.
- Make the "scheduled after entry" and "during hold" windows exclusive.

### 3.4 DeepSeek explanations (edit the existing prompts)
**Where:** `services/prompts.py`, `services/reviews.py`, `services/commentary.py`, `services/session_narrative.py`, `services/weekly.py`, `services/grounding.py`.

**a) Trade review prompt, v3 → v4.** Keep the current fields: grade, mistakes, strengths, suggestions, lesson_proposals and open_questions, because the learning loop uses them. **Add a plain-English block** to the same schema:

```json
"explain": {
  "headline": "≤ 25 words, plain English, what happened and the main why",
  "verdict": "GOOD_TRADE | LUCKY_WIN | UNLUCKY_LOSS | BAD_TRADE | NOT_ENOUGH_INFO",
  "why": [ { "text": "≤ 25 words", "direction": "helped|hurt|neutral",
             "reason_code": "TIME_DECAY", "evidence_refs": ["story.time_decay_inr"] } ],
  "next_time": [ "≤ 20 words each, max 3" ],
  "analyst_note": "2–4 sentences for an analyst: what to look at more closely"
}
```

- **The input becomes a story-first fact pack:** the ranked `story` reasons, the key numbers, the relevant news impacts and a short glossary. The raw metric groups stay at the end and are trimmed first when over budget. That makes input smaller and clearer for the model.
- **Rules added to the system prompt:**
  - plain words only, no internal key names
  - ₹ with 2 decimals
  - IST times
  - one idea per bullet
  - only causes that appear in `story`
  - say "unclear" when the data doesn't show it
  - "during", never "caused", for news

**b) Grounding additions** (edits to `grounding.py`):
- Each `why` item's `reason_code` must exist in `story`.
- `direction` must match the sign of that reason's ₹ impact.
- The banned internal-key regex (for example `opt\.`, `margin\.`, `exec\.`) must not match.
- News wording must not contain causal verbs ("caused", "because of the news").
- On failure: one repair retry, as today, then the template fallback from §3.1.

**c) Open-trade explanation.** `commentary.py`, which already runs on demand for open trades, gets the same `explain` block. The trigger is the "Explain so far" button. Results are cached for each snapshot window.

**d) Daily narrative.** `session_narrative.py` / `session_report.py` produce the Today page:
- an opening summary
- went well / went badly with one reason each
- the common thread
- news that mattered

`daily_brief.py` stays deterministic and becomes the fallback.

**e) Weekly per strategy.** `weekly.py` adds plain bullets built from reason-code totals across trades. For example: "7 of 12 losses had a missing hedge leg (−₹X total)." These always come with n and a range.

**f) When things run:**

| Item | Trigger |
|---|---|
| Trade explanation | On close, through the existing `schedule_review` and the 10-minute retry sweep |
| Open-trade explanation | On demand |
| Today page | End of session, plus on demand |
| Weekly | Existing beat job |
| News relevance | When an item is ingested (batched) |

### 3.5 Report builder: ordered for reading
**Where:** `services/report.py` and `services/report_export.py`.

- **Section order:** Summary (headline, verdict, why, next time) → Key numbers → P&L chart data → News that mattered → [folded] Entry checks, Legs & fills, Timeline, All context, Your actions, Settings & profile, All metrics, Provenance.
- **Each section** gets `importance: primary|secondary|technical` and `default_open`. The frontend and the exports use these to decide folding.
- **New block types:** `verdict`, `reasons` (helped/hurt list with ₹), `stat_strip`, `chart_series`, `news_impact` and `gate_checks` (pass/fail rows with a plain explanation).
  - The existing `kv`/`table`/`text`/`list` types stay for the technical sections.
  - The response version is bumped, and the old block types are still served.
- **Timeline:** alerts merged into one "active from → to" row each, IST times, no microseconds, and the episode legs added.
- **Exports:** the PDF and HTML exports render the primary sections as cards and the technical sections as an appendix.

### 3.6 Learning loop: kept, and fed better inputs
- `learning.py`: reason codes and news topics are added as DSL-addressable features, so lessons such as "trades entered against the model lose more" can be tested. There are no changes to the statistics: the Beta posterior, permutation tests, BH control and the promotion rules stay exactly as they are.
- `playbook.py` / `suggestions.py`: "try next time" plans may now come from top recurring reason codes.
- `changepoint.py`, `counterfactuals.py`, `stats.py`: logic unchanged; only the plain-English labels in their API output are added.
- Views (`views_learning.py`): add `plain_title`, `plain_summary` and `confidence_label` fields next to the existing ones. Nothing is removed.

### 3.7 Configuration
- **`Backend/.env.example` is the production configuration.** It is baked into the server image; the local `.env` is not used in production. **This plan does not edit `.env.example`, `.env` or `config/settings.py`.**
  - New behaviour runs under the flags that already exist (`INTELLIGENCE_ENABLED`, `INTELLIGENCE_REVIEWS_ENABLED`, `INTELLIGENCE_CONTEXT_ENABLED`, `INTELLIGENCE_SESSION_RECORD_ENABLED`).
  - Any extra on/off switch is an internal constant in `apps/intelligence/conf.py`.
- `.env.example` already has the layer fully on: `INTELLIGENCE_ENABLED=true`, `INTELLIGENCE_REVIEWS_ENABLED=true`, `INTELLIGENCE_CONTEXT_ENABLED=true` (finnhub, marketaux, rbi, fed), `INTELLIGENCE_SESSION_RECORD_ENABLED=true`, provider `qch`.
- Models (already set there): `deepseek-v4-pro` (REVIEW, DEEP) for trade, daily and weekly explanations, and `deepseek-v4-flash` (FAST) for news relevance and live commentary.
- **Budget:** `INTELLIGENCE_DAILY_BUDGET_USD=2` stays as is.
  - News relevance tagging and the explain blocks add calls, and they fit inside this budget through the existing guard and the R22 priority order.
  - The news classification is batched, so it costs few calls.
  - If the budget runs out, the template sentences are shown.
  - The measured cost is reported to the operator; changing the budget is the operator's call.

---

## 4. Frontend changes (`Frontend/src/features/intelligence/` only)

| File | Change |
|---|---|
| `ReportBlocks.tsx` | Add renderers for `verdict`, `reasons`, `stat_strip`, `chart_series`, `news_impact` and `gate_checks`; honour `importance` / `default_open` through `TerminalPanel collapsible` |
| `ReportPage.tsx` | Summary-first layout from §2.1; folded technical sections; the AI/template label |
| `EpisodesPage.tsx` | New "Verdict" column and one-line reason in the table; the drawer opens with the story and moves the key/value list into a folded section |
| `ReviewPanel.tsx` | Move the verdict and "why" to the top; keep findings, suggestions and the buttons below |
| `LivePage.tsx` | "What's happening now" sentence, active vs cleared alerts, a strike-distance bar, the "Explain so far" button |
| `SessionsPage.tsx` | Becomes the **Today** page (§2.2), with Day/Week toggle and IST date (fixes the UTC `toISOString` date) |
| `LearningPage.tsx` | A plain description for each view; lessons as sentences with confidence labels; statistics kept in a secondary line |
| `IntelligenceTabs.tsx` | Tab labels: Today · Trades · Live · Learning |
| `types.ts`, `queries.ts` | New block and field types; no endpoint removals |
| `glossary.ts` (new, inside the feature folder) | One-line plain meaning for every term, used by tooltips |

Formatting uses the existing `formatMoney` (en-IN), plus an IST date helper inside the intelligence feature.

---

## 5. Example: the TEST episode rewritten

**Before (today):** "Decision band: NO_TRADE (the engine does not enforce band sizing)", "margin.tqs −7.0241", "Open loss is 194% of the maximum risk", "seen 13598×", Zelenskiy headline.

**After:**
> **+₹2,156.74 so far (open, 4 days to expiry). Verdict so far: Lucky win.**
> "The trade is in profit because time passed with NIFTY staying below the 26150 call. But it was entered when the model said NO TRADE, and the protective short put never filled."
> ✓ Time decay added about ₹1,900 *(approximate)*
> ✗ Only 3 of the 4 legs filled; the short put is missing, so the risk is larger than planned
> ✗ Trade quality 21 was below the required 28, and the model's size was 0
> ! NIFTY came within 0.3% of the sold 26150 call on 8 Dec, 10:24 AM (worst point −₹2,188.51)
> ! Peak profit was +₹16,866.24 on 11 Dec; more than 25% of it was later given back
> **Next time:** skip NO-TRADE setups; take profit when giveback passes 25%.

---

## 6. Build order

| Step | What | Main files |
|---|---|---|
| 1 | Trade story: reason codes, ₹ impact, P&L attribution, open-trade story | `facts.py`, `analyzers/rules.py`, `analytics.py`, `live.py`, `report.py` |
| 2 | News relevance and impact | `context/tags.py`, `context/poller.py`, `context_view.py`, migration in `apps/intelligence` |
| 3 | DeepSeek explanations: trade v4, open-trade, daily, weekly, plus grounding additions | `prompts.py`, `reviews.py`, `commentary.py`, `session_narrative.py`, `session_report.py`, `weekly.py`, `grounding.py` |
| 4 | Report builder and exports reordered, new block types | `report.py`, `report_export.py` |
| 5 | Learning plain-language fields and new features | `learning.py`, `playbook.py`, `views_learning.py` |
| 6 | Frontend redesign | `Frontend/src/features/intelligence/*` |
| 7 | Evals and tests | `evals/golden/*`, `services/evals.py`, `Backend/tests/intelligence/*` |

Before step 6, a clickable visual mockup of the trade report and the Today page (using the TEST episode) is shared for approval of the look and the wording.

Implementation can run as three parallel streams (backend story/news, backend LLM/report, frontend) against the block and field shapes agreed in steps 1–4.

---

## 7. Testing and quality

- **Unit tests:**
  - reason-code calculations
  - P&L attribution summing to the total within a tolerance, with the remainder shown as "other"
  - news-window P&L
  - the exclusive event windows
  - IST formatting
- **New golden eval cases:**
  - `broken_condor_against_model`: this TEST episode, anonymised
  - `clean_theta_win`
  - `breached_short_strike_loss`
  - `news_window_loss`
  - `irrelevant_news_only`
  - `gave_back_profit`
- **New eval scores** (in `services/evals.py`):
  - reason_code validity
  - direction agreement
  - banned-key rate
  - causal-wording rate
  - readability (headline ≤ 25 words, bullets ≤ 25 words)
- **Regression:** existing review fields, suggestions, lessons and learning endpoints keep working unchanged.

---

## 8. Plain-English guide to everything in the intelligence system

### Tabs
- **Today** (was Sessions): what happened today, what went well and badly and why, and the news that mattered.
- **Trades** (was Trade episodes): every trade from first fill to full exit as one row. Click for the story, the AI review and the full report.
- **Live:** trades open right now: P&L now, how close the price is to your sold strikes, and active warnings.
- **Learning:** what the system has learned over many trades.

### Inside a trade
- **Report:** the full write-up of one trade (PDF, HTML or Markdown). *Content hash* = a fingerprint proving it wasn't changed. *Evidence frozen* = the facts were locked at close.
- **AI review:** after close, DeepSeek grades the decision from A to F, gives a verdict, explains why, lists mistakes and strengths, and suggests changes.
- **Suggestion buttons:**
  - **Acknowledge** = noted.
  - **Accept** = apply a settings change, and only to a paused strategy.
  - **Reject** = don't suggest this again.
- **Explain so far / Live commentary:** asks the AI to describe an open trade right now.
- **Data-quality flags:** warnings that a number is approximate. OPTION_PATH_APPROXIMATE means the P&L path was sampled about every 20 seconds.

### Entry scores (set by your risk profile)
- **RPS (entry score, 0–100):** "Is option premium rich, and is the price likely to stay in range?" It must reach the entry floor (35 for Conservative).
- **TQS (trade quality score):** a checklist score for how good the setup is. The Conservative threshold is 28.
- **IV score:** are options expensive compared with their own history? High is good for selling.
- **Decision band** (NO_TRADE / WATCH / sized bands): the model's own recommendation and size multiplier.
- **One entry per expiry:** at most one trade per expiry date.
- **"Margin +11.5":** how far above (+) or below (−) the bar the score was.
- **"Left out (neutral)":** parts of the score that couldn't be measured, so the score rests on part of its checklist (for example 82%).

### Prediction numbers
- **POP (chance of profit):** the model's probability that the trade ends in profit.
- **Expected net P&L:** the average result the model expected after costs.
- **Breach up / down:** the chance NIFTY crosses your sold call or put before expiry.
- **Max profit / max loss:** the best and worst case for the structure held.
- **IV rank / percentile:** where today's volatility sits within the past year.
- **IV/RV:** implied volatility compared with actual volatility; above 1 means options are pricey.

### Execution and cost numbers
- **Slippage:** how much worse (or better) the fill was than the expected price (100 bps = 1%).
- **Costs:** brokerage and fees, in ₹ and as a share of the trade.
- **Entry origin REBALANCE:** the normal route strategy orders take; not a manual bypass.

### Live alerts
- **Near short strike:** NIFTY is getting close to a strike you sold.
- **Open loss vs max loss:** the loss has reached X% of the worst case.
- **Profit giveback:** more than 25% of the peak profit has been given back, a hint to take profits.
- **Hedge leg unfilled:** a protective leg never filled, so the risk is higher than planned.
- **Stale prices:** no fresh prices, so live numbers are paused.

### Verdicts
- **Good trade:** a sound decision with a good result.
- **Lucky win:** a weak decision that happened to make money. Don't repeat it.
- **Unlucky loss:** a sound decision that lost money. Usually fine to repeat.
- **Bad trade:** a weak decision with a bad result.
- **Not enough information:** the data doesn't support a judgement.

### Learning views
- **Feed:** a running log of what the system noticed.
- **Lessons:** patterns being tested: Early hint → Looks real → Proven. One trade never proves anything.
- **Experiments:** "try this next time" plans tracked on later trades.
- **Edge monitor:** an alarm when a strategy's results suddenly get better or worse.
- **Performance:** average results by slice (weekday, entry time, IV level, news topic), with ranges.
- **Calibration:** whether predicted chances (like POP) match what actually happened over many trades.
- **Weekly:** an AI-written weekly review for each strategy, built from the totals.
- **What-if:** "what if the entry filter had been stricter?" Simulated, so treat it as a hint.

### News
- **Relevant / not relevant:** whether a headline matters for NIFTY or Indian markets.
- **Market reaction:** what NIFTY and volatility did 15–60 minutes after the news.
- **Trade impact in window:** how much each open trade gained or lost in that window. It shows timing, not proof of cause.

---

## 9. Open decisions (operator)

1. **Sending data to DeepSeek.** `PROGRESS.md` notes there is no written approval yet for sending trade data to the QCH/DeepSeek proxy, and that the API key needs rotating. Approval is needed before the review/explain layer is enabled outside local.
2. **Timezone.** Plan default: IST in all plain sections, UTC only in technical sections.
3. **Mockup sign-off** before the frontend build (step 6).

## 10. How this plan follows the hard rules in `Backend/CLAUDE.md`

| Rule | How the plan keeps it |
|---|---|
| R1 Advisory only | No change to suggestion apply or accept; new text is display-only |
| R2/R16 No interference | All new LLM and context work runs in the `celery-intelligence` worker; no engine hooks added; no readiness or Kafka changes; `apply_execution` benchmark and full suite re-run |
| R3 LLM never computes numbers | Reason codes, ₹ impacts, attribution and news impact are all Python; the model only words them; grounding is extended (§3.4b) |
| R4 Idempotent | The explain output is part of the existing review row (same idempotency key with the new `prompt_version`); news classification is keyed per item and model |
| R5 Honest statistics | n and ranges kept; the verdict separates decision from outcome; per-currency only |
| R6 Durability | Any new `intel_*` field or table is added to the flush guard and to `export_intelligence_dataset` |
| R8 No secrets | News titles and summaries are sanitised, delimited quoted data; no account ids or usernames in prompts; injection tests for the new prompts |
| R9 Tests use FakeLLM | All new tests use `FakeLLMClient`, with no network |
| R15 No simulation | No mocked data on screens; "unavailable" when a source is missing; live gate against QCH and real PAPER data at the end of each step. The UI mockup uses real TEST-episode values |
| R18 Point in time | The news impact uses only items with `published_at` inside the window; nothing is fetched at review time |
| R19 News is exposure, not cause | "during/after" wording enforced by grounding; cause only through tested lessons over n trades |
| R21 Reports immutable | The new layout bumps `report_version`; stored hashes are never silently changed |
| R22 Budget | News relevance classification has the lowest priority, after review, alert commentary, session summary and chat |
| R7 Conventions | Envelope, error codes, Idempotency-Key and pagination unchanged; new fields are additive |

Process: plan first and wait for OK at each step; small commits on `Ai-backend` / `Ai-frontend`; PROGRESS.md is updated at the end of each session; nothing is pushed without explicit approval.

## 11. Out of scope
- Strategy logic, option selection, entry gates, sizing, exits, order routing, broker sessions, market data ingestion, and any page outside Intelligence.
- Engine-side fixes (gate enforcement, unfilled-leg handling); reported as handled separately.
