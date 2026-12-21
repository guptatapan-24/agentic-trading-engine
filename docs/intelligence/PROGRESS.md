# Intelligence layer: progress

Branch: `feature/intelligence-layer` (from `Ai-backend` b0e5f1e). Python for all work: **3.10** (see NAME_MAP M3).

| Phase | Status | Notes |
|---|---|---|
| 0 Discovery and name map | **Done, approved by delegation ("you do the best")** | NAME_MAP.md, DESIGN.md, verify script + test |
| 1 Skeleton, LLM client, infra tables | **Done** | see Session 2 |
| 2 Episodes and deterministic metrics | **Done, enable on PAPER only after the human check** | see Session 3 |
| 3 LLM review, mistakes, suggestions | **Done, reviews off by default** | see Session 4 |
| 4 Capture, live monitor, report | **Done, enabled in .env / .env.example** | see Session 5 |
| 5 Learning loop | **Done** | see Session 6 |
| 6 Advisory, weekly, counterfactuals, evals | **Done** | see Session 7 |
| 7 QCH provider and LLM foundations | **Done, built but NOT enabled** | see Session 8; gates still open: written data-terms approval, rotate the pasted key |
| 8 Capture all operator selections + report v2 downloads (JSON/MD/HTML/PDF) | **Done, flag-gated** | see Session 9; verified on a throwaway DB, not yet on a real PAPER trade |
| 9 Session Record and the daily Intelligence Report (PDF) | **Done, flag-gated** | see Session 10; live gate run on a throwaway DB with the real gateway |
| 10 Outside context: calendars, news, announcements, daily brief | **Done, flag-gated** | see Session 11; live gate on real sources; IBKR news NOT built (see risks) |
| 11 Learning upgrades (FDR, shrinkage, change-point) + next-time playbook | **Done** | see Session 12; CUSUM tuned by simulation; live check on the real model |
| 12 CopilotKit chat with own context | **Planned** | |

## Session 1: Phase 0 report

### 1. What changed
New files only (no engine file edited, no model, no migration):
* `docs/intelligence/NAME_MAP.md`, `DESIGN.md`, `PROGRESS.md`
* `scripts/verify_intel_names.py` (37 models, 28 functions, 8 settings)
* `tests/intelligence/__init__.py`, `tests/intelligence/test_name_map.py`
* Local only, git-ignored: `.venv` (Python 3.10.11), `.venv/Lib/site-packages/sitecustomize.py` (adds `enum.StrEnum`).

Engine files touched: **none**.

### 2. Tests added
`tests/intelligence/test_name_map.py`: 2 tests, passing. Baseline of the whole suite on Python 3.10 / Windows:
**657 passed, 3 skipped, 18 failed** (all 18: `Byte count mismatch for gics_taxonomy.json`, research bundle hashes vs CRLF checkout; unrelated).

### 3. Assumptions in CLAUDE.md that turned out wrong
See NAME_MAP.md MISMATCHES M1-M14. The ones that change the design: M1 (models live in `allocation`), M3 (Python), M5 (no Django admin),
M6 (no idempotency decorator), M7 (`average_cost` unreliable), M9 (all existing views are CSRF-exempt, CSRF cookie comes from `GET /system/`), M10/M11 (no Fill->strategy FK, no order->snapshot FK).

### 4. Risks found
DESIGN.md section 9 (12 items). The three that matter most: the engine does not run on stock Python 3.10; the baked-in `CLEANUP_DATABASE_ON_START=true` flush wipes
intel_ data and staff users after Kafka/Flink were already reset; the strategy PATCH endpoint is unauthenticated and unguarded (pre-existing).

### 5. Next
Answer the seven questions in DESIGN.md section 10, approve NAME_MAP.md, then say "Start Phase 1". Phase 1 starts with a short plan for your OK (per section 8).

## Session 2: Phase 1 report (branch `feature/intelligence-layer`, created from `Ai-backend`)

Decisions taken on the user's delegation ("you do the best, without breaking the existing structure"): keep Python 3.10 local setup (no repo change for it); strict flush guard (any intel_ row blocks a flush);
add `intel_cursor`; entrypoint pre-check added; Gemini ids left to env; work on `feature/intelligence-layer` in both repos.

### 1. What changed
New app `apps/intelligence/`: `models.py` (PromptTemplate, LlmRunLog, IntelCursor + migration 0001), `llm/` (base, gemini, fake, circuit, runner), `guard.py`,
management commands `flush` (override) and `check_intelligence_flush_guard`, `views.py` + `urls.py` (`GET /api/v1/intelligence/health/`, staff-only, not CSRF-exempt), `conf.py`, `api_utils.py`, empty `analyzers/` and `services/`.

Engine files touched (all additive, none alters existing behaviour):
| File | Change | Why |
|---|---|---|
| config/settings.py | `apps.intelligence` in INSTALLED_APPS; `INTELLIGENCE_TASK_ROUTES` merged into `CELERY_TASK_ROUTES`; `INTELLIGENCE_*` block appended at the end | R13(a) |
| config/urls.py | one `path("intelligence/", include(...))` | R13(a) |
| supervisord.conf | `[program:celery-intelligence]` (queue `intelligence` only, prefork 1, same flags); not a readiness role | R13(b) |
| requirements.txt | `google-genai==2.28.0` | R11 |
| .env.example | `INTELLIGENCE_*` block, flag false, no secrets | R7 |
| entrypoint.sh | 2 lines: run `check_intelligence_flush_guard` before the destructive cleanup branch; no-op while no intel_ row exists | R6 |

### 2. Tests added
`tests/intelligence/test_phase1.py`: 31 tests (constraints, idempotency, all Fake modes, budget/token cap, cost accounting, Gemini client with SDK stubbed incl. retry/timeout/malformed/circuit breaker, factory, flush guard incl. override, health auth/secrets/CSRF, settings defaults, not a readiness dependency).
Full suite on Python 3.10: **688 passed, 3 skipped, 18 failed** = the same 18 pre-existing CRLF research failures as the baseline; no regression. `verify_intel_names.py`: 0 problems.
Frontend: tsc clean; vitest 81 passed, 12 failed (same 12 pre-existing).

### 3. Assumptions that turned out wrong
* Docker daemon is not running here and the local PostgreSQL 17 needs credentials I do not have, so **"migrations apply on PostgreSQL 16" is NOT verified**. Run: `DATABASE_URL=postgresql://... python manage.py migrate` against a PG16 and `sqlmigrate intelligence 0001`. The only non-trivial construct is the conditional unique constraint (supported by PostgreSQL and SQLite).
* No stable Pro-tier Gemini model is listed today (DESIGN section 11).
* The hard-rule "flag off changes nothing" holds: with `INTELLIGENCE_ENABLED=false` nothing hooks into the engine yet; the only runtime effects are 3 empty tables, one URL, and a guard command that is a no-op while the tables are empty.

### 4. Risks found
* The strict guard turns `CLEANUP_DATABASE_ON_START=true` + existing intelligence data into a startup failure (container exits with a clear message) instead of a silent wipe. That is the intended R6 behaviour, but note that the shipped `.env.example` sets the flag true: set it false once intelligence data matters.
* Cost accounting is blind until prices are configured (health reports it).
* Circuit breaker state is per process; fine for a 1-process worker.

### 5. Next: Phase 2 (episodes and deterministic metrics)
Plan, for your OK: `TradeEpisode`, `TradeEpisodeLeg`, `EpisodeMetrics`, `EpisodeEvidenceSnapshot` models/migration; `services/episodes.py` built on `reporting.attributed_fills`; `Fill` post_save signal (enqueue on commit) + 30 s sweep using `intel_cursor` + expiry sweeper; `services/metrics.py` with the metric catalogue in DESIGN.md; `backfill_episodes`; read API; fixtures for AAPL SMA and the NIFTY iron condor; `apply_execution` benchmark.

## Session 3: Phase 2 report (episodes and deterministic metrics)

### 1. What changed
* Migration `0002_trade_episodes`: `intel_trade_episode`, `intel_trade_episode_leg`, `intel_episode_metrics`, `intel_episode_evidence_snapshot` (immutable). All engine references are soft (R12) with denormalised identity columns.
* `services/episodes.py`: episodes rebuilt idempotently from the engine's own `reporting.attributed_fills` with the same weighted-average arithmetic (`reporting._apply`), key `episode:{instance}:{version}:{first_fill_execution_id}`, stock sign-flip splitting, option multi-leg episodes, exit-reason and entry-snapshot resolution, data-quality flags.
* `services/metrics.py` (catalogue in METRICS.md), `services/evidence.py` (whitelist pack frozen at close, sanitised free text, no account/conid/execution ids).
* `apps.py`: `post_save(Fill)` handler that, only when `INTELLIGENCE_ENABLED=true`, registers `transaction.on_commit` -> `process_fill.apply_async(retry=False)`; any failure is swallowed (sweep recovers).
* `tasks.py`: `process_fill`, `sweep_fills` (30 s, cursor `intel_cursor`, also re-checks instances with OPEN episodes to catch late commission), `sweep_expired` (15 min). Beat entries are added only when the layer is enabled.
* Read API (staff only): `GET /api/v1/intelligence/episodes/` (filters, limit/offset, `meta.total`) and `episodes/<id>/`.
* `backfill_episodes --portfolio --instance --since --dry-run --force`.
* Frontend: `/intelligence/episodes` page (per-currency summary with n, list, detail drawer with legs, flags, frozen-evidence hash, metrics) + nav item.

Engine files touched in this session: `config/settings.py` (beat entries only when enabled; no behavioural change when off). Frontend: `AppRoutes.tsx`, `AppShell.tsx` (one route + one nav item) and `tests/app.test.tsx` (its hard-coded nav list gained "Intelligence").

### 2. Tests added
Backend `tests/intelligence/test_episodes.py` (29) + `test_hot_path_benchmark.py` (1): hand-computed AAPL (50 sh @200.05, commission 1: gross 250, net 248, slippage 2.5 bps), reconciliation with `strategy_pnl` (stock, flip, condor), scale-in/partial exit, sign flip, NIFTY iron condor (credit 24 x 65 = 1,560, exit pnl 845, net 829, TQS/POP/margins/flags), unlinked snapshot, duplicate replay, late commission with frozen evidence, immutable snapshot, expiry (estimated P&L 1,560, no snapshot -> wait, broker still holds -> flagged, no bar -> unknown), signal hook (enabled/disabled, broker down, crashing builder never reaches the engine), sweep cursor, manual fills, secrets/prompt-injection sanitising, backfill idempotency, API auth/pagination/filters, MAE/MFE by hand.
Backend suite on Python 3.10: **718 passed**, 3 skipped, 18 failed = exactly the baseline research CRLF tests (unrelated). Frontend: 84 passed, 12 failed (the same 12 as the baseline); 4 new tests.
`apply_execution` before/after (60 fills x2 rounds, SQLite): 8.07 ms disabled vs 7.82 ms enabled = no measurable overhead (noise).

### 3. Assumptions that turned out wrong
* The "stable Pro model" gap: `gemini-2.5-flash` is refused for new accounts, so older ids cannot be assumed; use ids verified against the key (DESIGN section 11).
* Option episodes have no explicit order -> snapshot link; the time fallback exists and is flagged `OPTION_SNAPSHOT_UNLINKED` (confirmed in code and covered by a test).
* `StrategyInstance.version` is not the version in force at the first fill after a PATCH; the key uses the attributed `StrategyVersion.version` instead.

### 4. Risks found
* Exit reason is inferred from the nearest earlier strategy run (the engine has no order -> run link); in a burst of runs it can mislabel an operator exit. `UNKNOWN` is used rather than guessing when nothing matches.
* The expiry sweeper trusts `BrokerPositionSnapshot.positions` rows having `conid` and `position`/`quantity`; with another shape it waits (never closes wrongly). Verify against a real snapshot on PAPER.
* A closing fill arriving after an episode was closed as EXPIRED is ignored by the builder (expiry-owned episodes are skipped). Logged as a known edge.
* Option episodes cannot have MAE/MFE until live snapshots exist (Phase 4); flagged, not guessed.
* Full-history rebuild per fill is O(fills of that instance): fine at current volumes, optimise (resume from the last closed episode) if an instance reaches thousands of fills.
* The Gemini key was pasted into chat. It is stored only in the git-ignored `Backend/trading-engine/.env`. Consider rotating it, because chat transcripts are not secret stores.

### 5. Human check before enabling (CLAUDE.md)
Verify 2-3 real PAPER trades by hand: P&L vs your broker statement, MAE/MFE vs a chart, exit reason. Then set `INTELLIGENCE_ENABLED=true` on PAPER only. Run `python manage.py backfill_episodes --dry-run` first on the real database.

### 6. Next: Phase 3 (LLM post-trade review, mistakes, suggestions)
Evidence-pack-to-prompt builder, rule analyzers, PromptTemplate v1, grounded runner with FakeLLM tests, suggestion accept/reject with the R1 safety checks. Needs your choice of `INTELLIGENCE_MODEL_REVIEW` (suggested `gemini-3.6-flash`, verified working) and price variables.

## Session 4: Phase 3 report (LLM post-trade review, mistakes, suggestions)

### 1. What changed
* Migration `0003_reviews_suggestions`: `intel_trade_review` (unique per episode + evidence hash + prompt version + model, R4), `intel_mistake_finding`, `intel_suggestion`, `intel_review_feedback`, and `intel_idempotent_request` (replay store for state-changing endpoints; an extra table beyond the 20 planned).
* `analyzers/rules.py`: the 14 deterministic rules from CLAUDE.md (+ `MANUAL_INTERVENTION_PRESENT`), thresholds overridable via `INTELLIGENCE_RULE_THRESHOLDS`. Findings cite existing fact keys and run before the model; they are the whole review when the model is unavailable.
* `services/facts.py`: flat, citable fact map built only from the frozen evidence snapshot (+ sample size, last 10 episodes, param-schema limits), trimmed to `INTELLIGENCE_MAX_INPUT_TOKENS`.
* `services/prompts.py`: `trade_review` v1 (system prompt from CLAUDE.md plus data-not-instructions rules), output schema within Gemini's supported subset; template row is created on first use.
* `services/grounding.py` (R3): cited keys must exist; every number in text must match a fact (0.1% / rounding tolerance; small ordinals 0-5 allowed); PARAMETER suggestions must exist in the strategy schema, match the real current value, differ from it, and pass the real `plugin.validate_configuration` (merges defaults, cross-field rules such as fast < slow). Item problems drop the item (recorded in `rejected_items`); a bad number in the verdict or summary is fatal: one repair retry, then the deterministic fallback review.
* R5: a parameter suggestion without a defect finding and with fewer than `INTELLIGENCE_MIN_EPISODES_FOR_SUGGESTION` (8) closed trades is forced to `is_hypothesis=true` whatever the model says.
* `services/reviews.py`: orchestration with idempotency, budget/circuit/timeout fallbacks (fail open, R2), AuditEvent on fallback, a fallback is replaced by a real review on the next run. Reviews are queued by `schedule_review` after the episode-close commit, only when `INTELLIGENCE_REVIEWS_ENABLED=true`.
* `services/suggestions.py` (R1): accept/acknowledge/reject. Accept on a PARAMETER suggestion runs `update_instance` (the PATCH service) in a locked transaction and only when the instance is disabled, in FLAT/DISABLED/PAUSED, has no OPEN episode, no non-zero attributed position and no active orders; otherwise 409 `INSTANCE_NOT_SAFE_TO_CHANGE` with reasons. It never enables or activates anything; stale suggestions are refused (`SUGGESTION_STALE`).
* API (staff-only, CSRF-protected, Idempotency-Key required on POST, audited): `GET episodes/<id>/review/`, `GET reviews/`, `POST episodes/<id>/review/rerun/` (DB-counter throttle, 202 queued / `UNCHANGED`), `POST reviews/<id>/feedback/`, `GET suggestions/`, `POST suggestions/<id>/accept|acknowledge|reject/`.
* Gemini client: the schema sent to Gemini has `maxItems/minItems/minimum/maximum` removed (the API answered 400 INVALID_ARGUMENT for the full nested schema); the full schema is still enforced locally.
* Frontend: `ReviewPanel` inside the episode drawer (grade, n, rule-based vs model findings, hypothesis badges, accept/acknowledge/reject with confirmation, plain-language refusal reasons, feedback).
Engine files touched this session: `config/settings.py` (3 appended settings), `.env.example` (comments + 3 keys). Nothing else.

### 2. Tests added
Backend `tests/intelligence/test_reviews.py` (38): valid review, idempotent re-run (one model call), all fake modes, hallucinated number (repair then fallback; item-level drop), unknown evidence key, invalid parameter / constraint violation (fast >= slow) / wrong current value / unknown key, forced hypothesis vs defect, prompt-injection and secrets in the prompt, analyzer thresholds and citations, token trimming, budget exhausted, fallback replaced by real, trigger only when enabled, task never raises, accept on a safe instance (new version, still disabled), enabled/open-trade refusal, reject never applies, idempotency (replay, conflict, missing key), stale, CSRF and staff checks, read API, re-review threshold, rerun throttle, feedback, trading tables untouched.
Backend suite on Python 3.10: **757 passed**, 3 skipped, 17 failed (research CRLF tests only; baseline range 17-18). Frontend: **89 passed**, 12 failed (the same 12 pre-existing), +5 new.

### 3. Real-model check (not part of the test suite)
With the project key, `gemini-3.1-flash-lite` reviewed the NIFTY iron-condor fixture: schema-valid on the first call (7.9k input tokens, 0.9k output, 8.5 s), grade C, 3 model findings next to 5 rule findings, and one PARAMETER suggestion (rps_threshold 60 -> 65) that passed the real plugin and was labelled hypothesis. Nothing was rejected. Model notes (2026-10-07): `gemini-3.6-flash` and `gemini-3.5-flash` returned 503/504 under load during this session, `gemini-3.8-flash` 503, and a burst of 10 calls hit 429 RESOURCE_EXHAUSTED: **the key has a small quota**. `gemini-1.5-*` no longer exists (404); `gemini-2.5-flash` is refused for new accounts. Use `INTELLIGENCE_MODEL_REVIEW=gemini-3.1-flash-lite` (stable, worked) and set `INTELLIGENCE_DAILY_BUDGET_USD` plus the price variables.

### 4. Assumptions that turned out wrong
* The documented JSON-Schema subset is not enough: `maxItems/minimum/maximum` caused HTTP 400 on a nested schema (handled, see above).
* A single-use key per request is not enough inside a transaction: a duplicate-key insert poisons an enclosing atomic block, so `run_idempotent` uses a savepoint.
* "1.5 model" requested: Gemini 1.5 is retired, so it cannot be used.

### 5. Risks found
* Quota/capacity: expect fallbacks (rule-based reviews) when Gemini is overloaded or the quota is spent; the next run replaces a fallback by a real review. Consider a retry beat for fallback reviews (not added, to avoid silent spend).
* Facts are trimmed by dropping groups when over budget; the trimmed group names are not yet stored on the review.
* Accepting a PARAMETER suggestion needs the instance disabled; on a running strategy the only action is acknowledge, by design (R1).
* The key was pasted in chat: rotate it.

### 6. Human check before relying on it (CLAUDE.md)
Read 5 real reviews on PAPER trades; reject (feedback "Wrong or misleading") any that cite wrong numbers. Enable with `INTELLIGENCE_REVIEWS_ENABLED=true`, `INTELLIGENCE_LLM_PROVIDER=gemini`, `INTELLIGENCE_MODEL_REVIEW=...`, `GEMINI_API_KEY` in the real environment.

### 7. Next: Phase 4 (parameter capture, live monitor, full report)
`RunConfigSnapshot` hook on activation/version creation (additive try/except engine edit), deterministic live monitor with alerts, `GET episodes/<id>/report/`.

## Session 5: Phase 4 report (parameter capture, live monitor, full report)

### 1. What changed
* **Configuration (done for you).** Local `.env` (git-ignored): layer, reviews, provider `gemini`, model `gemini-3.1-flash-lite`, budget 2 USD/day, list prices 0.25 / 1.50 USD per million tokens, key. `.env.example` (copied into the image): the same, enabled, with an empty key (set `GEMINI_API_KEY` in the deployment environment; without it you still get episodes, live monitoring, rule-based reviews and reports). `config/test_settings.py` pins every intelligence setting to a safe value so no developer or deployment setting can leak into tests or reach Gemini.
* **Startup reset no longer crashes the container.** `entrypoint.sh` now SKIPS the destructive `CLEANUP_DATABASE_ON_START` reset (with a warning) when intelligence data exists and starts normally; a direct `manage.py flush` is still refused. (Phase 1 aborted the start instead.)
* **A. Capture.** `RunConfigSnapshot` per (instance, version): data-source flags (remote feature DB, option chain provider, option pre-trade risk, delayed data), regime at activation (realised-vol percentile when at least 60 bars exist), parameter hash, activation log, `advisory_shown` (empty until Phase 6), and a sanitised `intent_note` (500 characters, control characters and delimiters removed; shown to a model only as quoted data and never a source of "allowed" numbers). Episodes link to the snapshot in force at entry, and the frozen evidence pack carries it.
  Engine hooks (additive, try/except, savepoint, no-ops while disabled): `framework._create_version` and `activate_instance` call `_intelligence_capture`; `views.instances` (create) and `views.action` (enable) pass the optional `intent_note`.
* **B. Live monitor** (`services/live.py`, beat every 20 s, queue `intelligence`): marks and P&L from stored reference prices only. Stale or missing quotes pause it and raise one deduplicated LOW alert. Snapshots are written at most once a minute, plus on a material change or a new alert. Stocks: distance to the exit rule (SMA gap, RSI vs exit threshold, Donchian lower). Options: per-leg marks, % of max profit/loss, underlying distance to each short strike, breakevens, DTE, and profit giveback from the running peak against the soft-exit level. Live IV is labelled `EVALUATION_TIME_ONLY`. Alerts are templated text with dedupe, cooldown and escalation: ADVERSE_EXCURSION, SHORT_STRIKE_PROXIMITY, SOFT_EXIT_PROXIMITY, IV_EXPANSION_AT_LAST_EVAL, QUOTE_STALENESS, HEDGE_LEG_UNFILLED, STAGE1_BLOCKED, UNEXPECTED_MANUAL_ORDER. Commentary is on demand only, grounded, number-checked, throttled, and labelled "not an alert and not advice". Old snapshots of closed trades are thinned after 30 days.
  API: `GET episodes/<id>/live/`, `GET live/open-episodes/` (ETag), `GET live/alerts/?since=<cursor>`, `POST episodes/<id>/live-commentary/`.
* **C. Report** (`services/report.py`, generic section/block structure plus a Markdown renderer): `GET episodes/<id>/report/` and `?format=markdown`. Sections: trade header, parameters with gate margins and neutral-substituted components, fact timeline (signal, sizing, risk, fills with reference prices, live extremes, alerts, exit), predicted vs actual, model commentary (labelled, with sample size and "insufficient evidence" below 8 trades), findings, strengths, suggestions with decision endpoints, what was learned (proposed lessons only until the learning loop exists), provenance.
* **Frontend:** Live trades page (open trades, deterministic numbers, sparkline, strike distances, alerts, on-demand commentary), full report page with Markdown download, an Intelligence tab bar, a link from the episode drawer, and an optional "Intent note" in the strategy wizard (sent only when filled in, so existing payloads are unchanged).
Engine files touched this session: `framework.py` (+14 lines), `views.py` (+11), `entrypoint.sh`, `config/settings.py` (beat entries, one setting), `config/test_settings.py`, `.env.example`. Frontend: `AppRoutes.tsx`, `AppShell.tsx`, `CreateStrategyPage.tsx`.

### 2. Tests added
Backend `tests/intelligence/test_phase4.py` (32): capture on version creation, change and activation (different hash per version); activation hook and version creation survive a capture crash and a database error inside an outer transaction; no-op when disabled; intent-note sanitising and the prompt-injection path; regime capture; a hand-computed option snapshot (mark P&L 252 = +260 unrealised - 8 commissions, 18.0% of max profit, breakevens 24,524 / 21,976); throttling and material-change snapshots; stale and missing quotes; all eight alert rules including dedupe and escalation; no gateway or network calls and no new leases; one failing episode does not stop the monitor; pruning; tasks; live API (ETag, cursor, auth); commentary gating, grounding, idempotency and throttle; NIFTY and AAPL reports (every section, Markdown, no secrets).
Backend suite on Python 3.10: **788 passed**, 3 skipped, 18 failed (the same research CRLF tests). With the layer ENABLED the rest of the engine suite also passes (643 passed; one timing-based heartbeat test is flaky and passes alone in both modes). Frontend: **93 passed**, 12 failed (the same 12 pre-existing); 9 new.

### 3. Assumptions that turned out wrong
* The Phase 1 "refuse to start" behaviour of the flush guard would have taken the container down on the next restart once data existed; it is now skip-and-warn.
* The plugin's own peak P&L is not guaranteed in `state_data`, so giveback uses the monitor's own running peak and shows the plugin value only when present.

### 4. Risks found
* The layer is now ON by default in `.env.example` (as requested). Until you have read a few real reviews, treat its output as unverified. Without `GEMINI_API_KEY` it degrades to rule-based output, never to an error.
* The live monitor needs fresh `InstrumentMarketState` prices; if the engine's leases lapse it shows "waiting for fresh prices" and a LOW alert, not numbers.
* Alert thresholds are first guesses (50% / 80% of max risk, 1.0% / 0.3% from a short strike, 80% of the soft giveback); tune with `INTELLIGENCE_LIVE_THRESHOLDS` after watching a paper trade.
* The Gemini key was pasted into chat: rotate it.

### 5. Human check (CLAUDE.md)
Watch one PAPER trade live and read its report. Compare the mark P&L with your broker's unrealised P&L and the strike distances with a chart.

### 6. Next: Phase 5 (learning loop, no model training)
Predicate DSL, lesson evaluator and lifecycle (HYPOTHESIS -> SUPPORTED -> ESTABLISHED, forward-only confirmation), per-currency performance and calibration stats, learning feed, `export_intelligence_dataset`.

## Session 6: Phase 5 report (learning loop, no model training)

### 1. What changed
* **Migration `0005_learning_loop`:** `intel_lesson`, `intel_lesson_evidence`, `intel_performance_stat`, `intel_calibration_stat`, `intel_learning_event`, `intel_suggestion_outcome`.
* **Predicate DSL** (`services/dsl.py`): `{"all"|"any": [{"metric","op","value"}]}`, up to 5 conditions, ops `< <= > >= == != in`, validated with jsonschema. Only EpisodeMetrics keys are accepted (exact keys plus the `entry.`, `entry.prev.` and `exit.` indicator patterns). Unknown metrics and operators are rejected, and so are money-valued metrics (R5: no cross-currency money; use bps and ratios). A missing metric makes a predicate "not applicable", never false. Duplicate detection without embeddings: identical normalised predicate, or the same metrics and operators with thresholds within 10%.
* **Lessons from reviews:** prompt template is now v3 and teaches the DSL with a worked example (the first real Gemini attempt proposed an invalid metric `tqs` and a malformed effect; the validator rejected it and recorded why; with the example the next real call produced a valid lesson). A proposal becomes a lesson only if it validates, matches the trade it came from, is not a duplicate, and the weekly cap (default 5) is not reached.
* **Evaluator on every closed episode** (`services/learning.py`): deterministic and idempotent, counts are recomputed from the evidence rows, never incremented. The trade that proposed a lesson is stored with weight 0 and never counts for it. PAPER and delayed-data trades count at half weight. Beta posterior over weighted evidence; effect size with a seeded bootstrap interval. Lifecycle: HYPOTHESIS -> SUPPORTED (n >= 8 + log2(1 + lessons under test), posterior >= 0.8, effect has the expected sign) -> ESTABLISHED (n >= 20 and >= 8 FORWARD trades, opened after promotion, with posterior >= 0.8; historical trades can never establish a lesson); REFUTED (posterior <= 0.3, or forward posterior <= 0.4 after 8 forward trades, including a previously supported or established lesson); RETIRED after 180 days without a matching trade.
* **Statistics:** `PerformanceStat` per currency and per slice (strategy, version, instrument, regime, structure, mode) with n, wins, mean bps and a 95% bootstrap interval (none when n < 2); `CalibrationStat` for the model's probability of profit (bins and Brier score). Shift events (`STAT_SHIFT`, `CALIBRATION_SHIFT`) fire only for well-sampled data (n >= 8, or n >= 20 overall and >= 10 in the bin). `SuggestionOutcome` (HELPED / HURT / INCONCLUSIVE with n and interval) after >= 8 trades on the new version.
* **Events and feed:** `LearningEvent` after every episode (created, reinforced, contradicted, promoted, retired or refuted, stat shift, calibration shift, suggestion resolved), deduplicated, cursor = id. Daily task retires stale lessons, resolves suggestion outcomes and logs the digest.
* **Prompts now see what was learned:** the evidence facts for the next review include the applicable lessons (with status and n) and the strategy's track record (n, mean, interval); the report's "what the system learned" section lists lessons created, supported or contradicted by that trade.
* **API (staff-only):** `GET learning-feed/?since=`, `GET lessons/`, `GET lessons/<id>/` (with evidence), `GET performance/`, `GET calibration/`, `GET digest/?days=&format=text`. **Export:** `manage.py export_intelligence_dataset --out DIR [--include-evidence]` writes JSONL per table plus a manifest with row counts and SHA-256 (backup and offline analysis; nothing trains on it).
* **Frontend:** Learning tab (digest, feed in plain language, lessons with status, n and interval, a lesson drawer that shows the evidence and says the origin trade does not count, per-currency performance, calibration).
Engine files touched this session: `config/settings.py` and `config/test_settings.py` (a daily beat entry and one threshold setting). Nothing else.

### 2. Tests added
Backend `tests/intelligence/test_learning.py` (43): DSL validation and normalisation, evaluation semantics, equivalence, effect parsing; lesson creation (matching, invalid, non-matching, duplicate, weekly cap, fallback); lifecycle on synthetic streams (supported only with enough agreeing trades, forward-only establishment, a supported lesson later refuted, refuted from the start, PAPER and delayed down-weighting, idempotent reprocessing, the multiple-testing guard, retirement); performance per currency with n and intervals; shift and calibration events never on tiny samples; suggestion outcomes (helped, hurt, inconclusive, waits for enough trades); prompt upgrade; end-to-end review -> lesson -> report -> next prompt; tasks; API; digest; export (checksums, no secrets); flush guard.
Backend suite on Python 3.10: **831 passed**, 3 skipped, 18 failed (the same research CRLF tests). Frontend: **97 passed**, 12 failed (the same 12 pre-existing); 4 new.

### 3. Real-model check
`gemini-3.1-flash-lite` with prompt v3 on the NIFTY condor fixture: valid review, one parameter hypothesis, and one lesson (`opt.tqs < 60 AND opt.decision_band == WATCH`) accepted into the lesson table as a HYPOTHESIS. The model chose `direction: positive` for a statement that says "avoid", i.e. it contradicted itself. The prompt now says what `direction` means, but this shows why lessons are only hypotheses: the evaluator decides from the data, and a lesson whose direction is wrong will simply collect contradicting evidence. Read new lessons before trusting them.

### 4. Assumptions that turned out wrong
* The documented DSL was not enough for the model; a worked example and an explanation of `direction` were needed (prompt v3).
* "ESTABLISHED needs forward trades" cannot be judged on history: promotion time is the clock, so a lesson that is promoted from a large back-catalogue is deliberately not established until later trades confirm it.

### 5. Risks found
* **Expectation (by design):** with roughly one entry per expiry per instance, lessons stay HYPOTHESIS or SUPPORTED for a long time. That is correct behaviour, not a bug. Performance intervals will be wide; the digest says so.
* Bootstrap intervals on 8 to 20 trades are rough guides only.
* Lesson statements come from a model and are put back into later prompts after sanitising, labelled by status and n; a poor lesson that reaches SUPPORTED by chance is possible at small n, which is why the bar rises with the number of lessons under test.
* All current trades are PAPER, so evidence counts at half weight until live trades exist.

### 6. Human check (CLAUDE.md)
Replay history (`backfill_episodes`, then let reviews run) and confirm lessons promote and refute sensibly; read the first dozen lesson statements against their predicates.

### 7. Next: Phase 6 (pre-trade advisory, weekly review, counterfactuals, evals, operations)
`PreTradeAdvisory` on create / change / activation (never blocks), weekly deep review, counterfactual sweeps, `run_intelligence_evals` (a new prompt must beat the active one), Prometheus gauges, `RUNBOOK.md`, security and redaction tests.

## Session 7: Phase 6 report (advisory, weekly review, counterfactuals, evals, operations, security)

### 1. What changed
* **Migration `0006_advisory_evals`:** `intel_pre_trade_advisory` (the 20th planned table) and `eval_scores` on `intel_prompt_template`.
* **Pre-trade advisory** (`services/advisory.py`). Built on create, parameter change and activation, and by `POST advisories/preview/` for unsaved settings (no writes). It contains: lessons that held up and can apply (a lesson whose pattern is ruled out by the proposed parameters is excluded; hypotheses appear only when they clearly apply, labelled "not evidence yet"), the strategy's per-currency track record with n and intervals, open suggestions, a calibration warning (only with n >= 20), and a comparison with past runs of the same strategy (what changed in the parameters, and how that run did, with n and interval; HIGH if the very same settings lost over >= 8 trades). It is returned as an additive `advisory` field on the strategy create, PATCH (parameter changes only) and enable responses, recorded once per instance, parameters, trigger and day, and remembered as `advisory_shown` on the run-config snapshot. It never blocks and never raises into the caller (tested with a crashing builder). The optional acknowledgement for HIGH is off (`INTELLIGENCE_ADVISORY_REQUIRE_ACK=false`) and informational even when on.
* **Weekly / per-strategy review** (`services/weekly.py`, daily sweep, `POST strategies/<KEY>/weekly-review/`). Aggregated facts only (counts, intervals, lesson states, finding frequencies, calibration). Below 8 closed trades no model is called and the review says "Insufficient data". Otherwise the model must cite keys, quote only numbers from the facts, and give each hypothesis a test plan; ungrounded items are dropped; a bad headline falls back to a deterministic summary. Uses `INTELLIGENCE_MODEL_DEEP`, or the review model when that is unset.
* **Counterfactuals** (`services/counterfactuals.py`, hypotheses only). (a) Option filter sweep on stored evidence: RPS, IV score, TQS cutoff, breach ceiling, WATCH exclusion; reports the number of comparisons and an interval corrected for them (`holds_after_correction`), and states that filters can only be tightened. (b) Stock replay: runs the real plugin `evaluate()` over persisted bars using the engine's own indicator code (`streaming.flink.jobs.processing.compute_indicator`, so the Cutler RSI and the Donchian channel excluding the current bar match live trading) with a flat cost model; its `fidelity` list says what is not modelled (sizing, risk, order types, real commissions, delayed data, fills at signal close). Option strategies are refused.
* **Evals** (`services/evals.py`, `run_intelligence_evals`). Five golden cases scored on schema validity, grounded-item rate, invented-number rate, parameter validity, agreement with the analyzers, and advice discipline (a one-trade parameter change presented as fact fails). A candidate prompt must not regress any hard metric and must have a strictly better composite. **A newer prompt defined in code is now only an inactive candidate**; it replaces the active one solely through `run_intelligence_evals --prompt-version N --activate`. Scores are stored on the templates.
* **Operations.** `GET metrics/` (Prometheus text; staff session or bearer `INTELLIGENCE_METRICS_TOKEN`): reviews pending, failures by status, spend, budget and alarm, circuit breaker, lessons by status, suggestion reject rate, Brier score, open episodes, HIGH alerts. Health now includes `operations` (pending reviews, failures, budget alarm, last model review). A budget alarm AuditEvent is written once a day when spend passes 80% (`INTELLIGENCE_BUDGET_ALARM_PCT`). `docs/intelligence/RUNBOOK.md`: health, switching off, re-running, rotating prompts, spend control, backup and the cleanup flag, Gemini egress and data-handling, known limits.
* **Security.** Every string in a frozen evidence pack (names, symbols, parameters, signal and risk reasons, exit subtype, engine JSON) is now sanitised recursively, and so are the commentary, weekly and advisory payloads; the advisory also echoes sanitised parameters. Redaction tests prove that no account id, contract id, session token, execution id, idempotency key or API key reaches any prompt; injection tests put hostile text into every free-text field that can reach a prompt and check the data block, markers, control characters and lengths. All new POST endpoints are staff-only, CSRF-protected, idempotent where state changes, and rate-limited with database counters.
* **Frontend:** advice banner in the strategy wizard review step and in the edit panel (renders nothing if the API errors or returns something unexpected); Learning tab gained Weekly (reviews, "review now") and What-if (filter sweep with the number of comparisons and the warnings).
Engine files touched this session: `apps/strategies/views.py` (+17 lines, additive advisory field via a try/except helper), `config/settings.py` and `config/test_settings.py` (settings, one beat entry). Frontend: `CreateStrategyPage.tsx`, `EditStrategyPanel.tsx` (one banner line each).

### 2. Tests added
Backend `tests/intelligence/test_phase6.py` (28): advisory content rules, API hooks on create/PATCH, failure isolation, disabled no-op, dedupe, preview/list/acknowledge; weekly review (insufficient data without a model call, grounding, idempotency, deep model, fallbacks, sweep, API); option sweep and stock replay (engine indicator code used, costs, fidelity notes, option strategies refused); evals (scoring, reckless advice punished, promotion rules, hard-metric regression, command); metrics endpoint and token, budget alarm, health; redaction and injection across every prompt; staff-only and CSRF on all new endpoints.
Backend suite on Python 3.10: **860 passed**, 3 skipped, 17 failed (the same research CRLF tests). With the layer enabled the other 644 engine tests also pass. Frontend: **101 passed**, 12 failed (the same 12 pre-existing); 4 new.

### 3. Real-model check
Weekly review of 12 synthetic trades with `gemini-3.1-flash-lite`: valid, labelled "insufficient data" by the model itself, with one finding accepted and two ungrounded items dropped by the validator. `gemini-2.5-pro` no longer exists, and `gemini-pro-latest` / `gemini-3.1-pro-preview` answer 429 on this key, so `INTELLIGENCE_MODEL_DEEP` stays empty and weekly reviews use the review model.

### 4. Assumptions that turned out wrong
* The first advisory banner crashed existing wizard tests when the API returned an unexpected payload; advice components must tolerate any response, now enforced.
* The budget guard silently did nothing for a while in testing because a Decimal times float error was swallowed by the "never raise" wrapper: found by test, fixed; the lesson is that fail-open code needs tests that assert the positive effect.
* The stock replay first found no trades because indicator roles live in the input parameters, not in the role field; replay now reads them the way the engine does.

### 5. Risks found
* Deep-model reviews need a Pro-tier model your key cannot use today; the weekly review is therefore as good as the Flash-Lite model.
* Counterfactuals are easy to over-read. The UI and API repeat the comparison count and the "hypotheses only" warnings; keep it that way.
* Prompts are now frozen to the active version until a candidate wins the golden evals; the golden set is small (5 cases) and synthetic. Add real anonymised cases as trades accumulate.
* Free-tier Gemini quotas are tiny (429 after a handful of calls). Real use needs a paid key with data-handling terms you have read (RUNBOOK section 7).

### 6. Status
All six phases are implemented and committed on `feature/intelligence-layer` in both repos. Remaining work is operational: provide a Gemini key with adequate quota in the deployment environment, run `backfill_episodes --dry-run` on the real database, enable on PAPER, read the first reviews, and merge after your review.

## Session 8: Phase 7 report (QCH provider and LLM foundations)

### 1. What changed
New: `llm/qch.py` (`QchClient`: JSON mode with the schema in the prompt, local validation by the runner, `chat()` with tool calling, `stream()`, retries on 429 with `Retry-After` / 5xx / network errors, no retry on 4xx, circuit breaker, gateway cost from `x-litellm-response-cost`, key scrubbed from every error, cut-off answers retried once with double the token budget), `llm/limiter.py` (Redis lease-based concurrency limiter shared by all processes, per-process fallback when Redis is down), `manage.py check_llm_provider` (live smoke test with synthetic prompts, writes nothing).
Additive edits: `llm/base.py` (`LlmResult.cost_usd`, `ChatResult`, optional `chat`/`stream`, `LlmMalformedResponse` carries usage and cost), `llm/runner.py` (provider-reported cost wins; failed and cut-off calls are now accounted in the budget), `llm/circuit.py` (`qch_breaker`, `breaker_for`), `llm/__init__.py` (provider `qch`), `views.py` and `services/ops.py` (health and metrics report the active provider's breaker and key presence), `config/settings.py` and `config/test_settings.py` (QCH settings; tests force `REMOTE_FEATURE_DB_URL=""`), `.env.example` (placeholders only, provider unchanged), RUNBOOK 7b, NAME_MAP M15-M18.
Engine (trading) files touched: **none**. The default provider is still what `.env` says; nothing was switched on and no trading data was sent anywhere.

### 2. Tests added
`tests/intelligence/test_phase7.py`: 26 tests (HTTP mocked with `responses`, shapes taken from the live gateway): JSON mode and cost/usage parsing, fenced JSON, thinking off, cut-off retry with doubled budget and ceiling, failed-call accounting, 429/5xx retry, 4xx no retry with the key scrubbed, breaker opening, timeout mapping, tool calls, stream assembly with reasoning hidden, limiter cap/lease expiry/Redis-down fallback, runner cost, factory, health without the key, key never logged, flag off builds no client, deep-model timeout.
Suite on Python 3.10: **1061 passed, 3 skipped, 17 failed** = exactly the documented research CRLF baseline. `apply_execution` before/after: 6.77 ms vs 6.52 ms (no overhead). `verify_intel_names.py`: 0 problems.

### 3. Live gate (R15), 2026-10-23, real gateway, synthetic prompts only
`check_llm_provider` passed for `deepseek-v4-flash` and `deepseek-v4-pro`: JSON, tool call, streaming, cost header.
Golden-set eval, prompt v3, 5 synthetic episodes:
| | schema valid | grounded items | invented numbers | analyzer agreement | composite | cost / review | time / review |
|---|---|---|---|---|---|---|---|
| flash | 1.00 | 0.95 | 2.3% | 1.00 | 0.85 | ~$0.006 | ~26 s |
| pro, run 1 | 0.80 (1 cut off) | 1.00 | 0.0% | 0.88 | 0.95 | ~$0.022 | ~67 s |
| pro, run 2 (after the cut-off retry) | 1.00 | 0.94 | 3.2% | 0.90 | 0.83 | ~$0.031 | ~96 s (max 214 s) |
**Conclusion: on 5 cases the models are indistinguishable.** Pro's composite moved 0.95 to 0.83 between two runs of the same cases, and run 1 looked better only because the failed case dropped out of its averages. Flash is the review default (about 5x cheaper, about 4x faster). Pro stays optional for weekly/deep work. Do not read more into these numbers; the golden set needs real anonymised cases (Phase 11).

### 4. Assumptions that turned out wrong
* Pro needs more than the planned thinking headroom on long evidence packs (a 4096 headroom truncated a real answer); fixed by the doubled-budget retry. The review timeout must be at least 120 s, deep 300 s.
* The "no reasoning column" claim: `thinking_tokens` already existed (M15). The prompt is v3, not v1 (M16).
* Three tests failed in the full suite only because the developer `.env` now holds `POSTGRES_*` and `FINNHUB_API_KEY` values (broker-session environment and Finnhub key-precedence tests read the process environment). With `.env` loading disabled they pass. Pre-existing hermeticity issue in engine tests, not changed here (not my files).

### 5. Risks found
* Parameter suggestions: in the eval, each model proposed one PARAMETER suggestion that the real `validate_configuration` rejected (the validator did its job; n=1 each). A prompt improvement item for Phase 11.
* Data egress to DeepSeek is unapproved in writing. Do not enable reviews on real data first.
* The QCH key and database/Finnhub/Marketaux credentials were pasted into chat: rotate them.
* The working copy is on `feature/nfo-ingestion` with other uncommitted engine edits; nothing from this session was committed.

### 6. Next
Phase 8 (capture all operator selections including risk profile, journal, report v2 with PDF). It needs a plan for your OK first. Gate before real use: written data-terms approval and key rotation.

## Session 9: Phase 8 report (operator selections, journal, report v2, downloads)

### 1. What changed
* **Branches:** backend is now on `Ai-backend` and frontend on `Ai-frontend` (both fast-forwarded to their `origin` tips; the old `feature/nfo-ingestion` working copies were stashed, not discarded). Nothing committed or pushed.
* **Migration `0007_operator_journal_reports`** (additive): `intel_operator_event` (append-only journal), `intel_report_artifact` (frozen reports, immutable, unique per content hash), `intel_run_config_snapshot.selection`.
* **Selections** (`services/capture.py`): ticker, exchange, currency, asset class, strategy, timeframe, execution mode, portfolio id, risk/order policy, target configuration, and the **risk profile with what it sets**, read from the saved instance and from the engine's own `risk_profiles` module (no copied numbers), plus whether the running parameters still equal the profile. The portfolio NAME is deliberately not stored (R8; see below).
* **Journal** (`services/journal.py`, `services/engine_events.py`): the request (whitelisted, sanitised), notes (append-only, not one overwritten field), and, by a 60 s cursor sweep with exactly-once keys, every new strategy version with its exact diff, every strategy action once it settles, and every manual order. Suggestion decisions, review feedback and advisory acknowledgements are journalled by the intelligence endpoints. The actor is `UNKNOWN` when the engine endpoint carried none.
* **Evidence pack v2:** `operator` block (selection, profile, journal slice, hours between the last settings change and entry, changes / manual orders / actions during the hold). Four new deterministic rules: `PROFILE_GATE_MARGIN_TINY`, `PARAM_CHANGED_NEAR_ENTRY`, `PROFILE_CHANGED_DURING_HOLD`, `MANUAL_ORDER_DURING_HOLD`. Operator notes can never make a number "allowed" in grounding.
* **Report v2:** sections "What you selected" and "Your inputs around this trade" (trades closed before capture existed say "Not captured" instead of inventing inputs), provenance and versions, frozen artifact with SHA-256. Formats `json | markdown | html | pdf` with server-chosen file names. PDF via `reportlab==5.0.0` (now in `requirements.txt` and installed in the venv), deterministic bytes, text searchable.
* **Frontend:** the report page has Download PDF / HTML / Markdown, shows the frozen hash and version, saves the server's file name, and shows the server's error message instead of saving an error page.
Engine files touched: `apps/strategies/views.py` (the existing `_intelligence_intent_note` helper now passes the request, trigger and actor; one new call in the PATCH path; all try/except), `config/settings.py` and `config/test_settings.py` (settings, one beat entry), `requirements.txt`, `.env.example`. Frontend: `ReportPage.tsx`, `types.ts`, one test file.

### 2. Tests added
Backend `tests/intelligence/test_phase8.py` (25): selection capture and R8, three risk profiles read from the engine module, drift detection, unknown profile reported not guessed, journal idempotency / append-only / sanitising / no-op when disabled / never raises, the real PATCH endpoint journalling the request, note and version diff, hook failure not affecting the engine request, sweep exactly-once and cursor, actions only once settled, manual orders, intelligence-endpoint journalling, frozen pack contents without secrets, injection note not usable as a number, the four rules, report sections, pre-capture trades, download formats, determinism, artifact versioning, open trades never stored, PDF switch / missing library, hostile characters in PDF and HTML, dataset export and flush guard coverage. Two older assertions were updated (two new sections; `pdf` is now a valid format).
Frontend: 2 new tests (downloads and file name; server error message).
Backend suite (Python 3.10, `.env` loading disabled): **1085 passed, 3 skipped, 18 failed** = the 17 known research bundle failures + `test_a_run_that_did_work_writes_through_the_throttle`, an engine test that fails when two timestamps land on the same Windows clock tick (it passes 3 of 4 runs alone). `apply_execution` before / after: 7.98 ms vs 8.12 ms (+1.8%, noise). Frontend: **130 passed, 14 failed**; the same 14 fail without my changes (measured by stashing them).

### 3. Assumptions that turned out wrong
* The existing "no secrets in the export" test caught that the portfolio name embeds the broker account id (`P-DU-...-USD`): the name is not stored. Free text that looks harmless (names) can carry identifiers.
* My first journal code caught `IntegrityError` inside the atomic block, which broke the transaction on a repeated key; found by test, fixed.
* The staff-only rule (R7) does not hold on this branch: the commit "Intelligence API: open to everyone" made `staff_required` a pass-through. Downloads and the journal are therefore reachable without a login.
* `NOTE_CONTRADICTS_RULES` (planned) is dropped: a note-versus-metrics contradiction cannot be detected deterministically; the model sees the note as quoted data instead.
* Hooks for versions / actions / manual orders became a cursor sweep instead of signals (no code runs in the engine's transactions, nothing is lost if the broker is down).

### 4. Risks found
* **The intelligence API, including the journal and downloadable reports, is open to anyone who can reach the server** (team decision on this branch). Reports carry P&L and parameters. Restrict access at the network level, or restore the staff check, before exposing the app.
* `origin/Ai-backend`'s `.env.example` contains a real-looking Gemini API key (committed upstream). Treat it as exposed and rotate it. I did not copy it anywhere or blank it.
* Settings changes made outside the API (shell, admin) are still journalled by the sweep, but their actor is `UNKNOWN`.
* PDF text is Latin-1 (built-in font); other scripts are replaced with `?`. Docker / Pillow wheel installation was not verified (no Docker daemon here).
* Old stashes remain (`git stash list` in the backend folder). They are safe to drop once you are happy with the branch switch.

### 5. Human check before relying on it
Create a PAPER instance through the wizard, let it trade, open its report, download the PDF, and confirm every selection you made (ticker, strategy, timeframe, risk profile) appears. This was verified end to end on a throwaway database with the real endpoints, not on a broker-connected PAPER trade.

### 6. Next
Phase 9: Session Record and the daily "Intelligence Report" PDF (reuses `strategy_ledger` rows; per market zone and currency).

## Session 10: Phase 9 report (Session Record and the daily Intelligence Report)

### 1. What changed
* **Migration `0008_session_record`** (additive): `intel_session_record` (one row per exchange zone and exchange-local date; OPEN while the session runs, FINAL after it, then immutable).
* **`services/session.py`:** builds the record from stored rows only (no broker, market-data or LLM call). Decisions come from the engine's own `strategy_ledger` (reused, not reimplemented), the many "no trade" evaluations are grouped (count, first / last time, the closest a gate came to passing, e.g. "RPS 59 vs 60 (-1)"), strategies with no evaluation at all are listed, trades closed / opened / open at the close, alerts, the operator journal, risk checks that did not simply approve, material reconciliation breaks, kill switches, data-quality flags (each trade counted once). One exchange is one currency (NSE = INR, NYSE = USD, never summed). Money is stored with two decimals. Everything is sanitised once at the end of the build (R8).
* **`services/session_narrative.py`:** optional model summary after the close. It gets only the flat fact map (no free text), must cite fact keys, and may quote only numbers that exist in them; an ungrounded summary is discarded and the report says why. Highlights with bad citations are dropped individually. Fails open for every kind of outage.
* **`services/session_report.py`:** the record as report sections (source status, headline, the session in brief, timeline, trades, decisions not taken, open positions, your inputs, alerts, exceptions and data quality, provenance) and the combined **"Intelligence Report - 14 October 2026"** for all exchanges, each exchange in its own sections.
* **API (read-only):** `GET sessions/`, `GET sessions/<zone>/<YYYY-MM-DD>/`, `GET reports/daily/?date=&zone=&format=json|markdown|html|pdf`. A daily report is stored as a frozen artifact only when every included exchange's record is FINAL; otherwise it is a live view and nothing is stored. Reading never writes a record.
* **Beat:** `build_session_records` every 5 min (today's and yesterday's record per exchange that has strategies; freezes after close + `INTELLIGENCE_SESSION_FINALIZE_MINUTES`, default 30). Flag `INTELLIGENCE_SESSION_RECORD_ENABLED` (code default false, `.env.example` true).
* **Shared:** `report_export.respond()` now serves every format for both trade and daily reports. PDF layout improvements found by looking at the real pages (title, money format, as-of time, column widths, evidence table).
* **Frontend:** Sessions tab and page (date, exchange, the report on screen, Download PDF / HTML / Markdown, live-vs-frozen notice, stored sessions); `download.ts` and `ReportBlocks.tsx` shared with the trade report page.
Engine (trading) files touched this session: **none** (settings and beat entry only).

### 2. Tests added
Backend `tests/intelligence/test_phase9.py` (28): NSE record with the trade, the grouped skipped decisions and the closest gate; exchanges / currencies never mixed; idle strategies listed; in-session open position; journal, alerts in the right session; building only reads (no INSERT / UPDATE / DELETE issued); OPEN until close then FINAL with narrative; FINAL immutable and late changes do not rewrite it; idempotent rebuild; `run_all` for today / yesterday per exchange and flag off; narrative kept when grounded, discarded for an invented number, per-highlight dropping, fail-open for timeout / malformed / no model / switched off, quiet day, injection through a strategy name; daily report title, sections and honest source status; frozen only when every record is FINAL; JSON / HTML / Markdown / PDF, deterministic PDF bytes, frozen artifact; live view never stored; clear errors; PDF switch and missing library; session endpoints; guard / export coverage; beat task fails open; trade-report endpoint after the responder refactor.
Frontend: 3 new tests (page content and notices; exchange filter and PDF download under the server file name; server error message).
Backend suite (Python 3.10, `.env` loading disabled): **1112 passed, 3 skipped, 17 failed** = exactly the known research bundle failures. `apply_execution` before / after: 8.06 ms vs 8.22 ms (+2.1%, noise). Frontend: **133 passed, 14 failed** (the same 14 as without my changes).

### 3. Live gate (R15), real QCH gateway, synthetic fixtures on a throwaway database
Ran the whole pipeline: two sessions (a NIFTY condor day with three skipped evaluations and one closed trade; an AAPL day), real `deepseek-v4-flash` narratives, frozen records, a daily report with PDF / HTML / Markdown. Both narratives were accepted (every number and citation verified): about $0.002 and 10 s per session. I rendered the PDF to images and read the pages. That found and fixed: a doubled title, 8-decimal money, "as of 00:00" for a closed session, words broken in narrow columns, citation lists drowning the text, a Python dict printed in the headline, and a trade counted twice in the data-quality flags (each of these was invisible to unit tests).

### 4. Assumptions that turned out wrong
* The injection test found that a strategy name containing our prompt's data marker reached the model prompt through the "not taken" facts. The whole record is now sanitised once at build time.
* The engine's ledger labels a stock entry signal that produced no target as `NO_TRADE`; in the AAPL fixture both the entry and the exit therefore appear under "decisions not taken". With real targets they appear as `TARGET_SET`. The report shows what the engine recorded; it does not reinterpret it.
* Planned `intel_session_event` rows are not a table: the timeline lives inside the record's JSON (capped at 300 entries).

### 5. Risks found
* **Report-day convention:** I used the exchange-local session date, as proposed; if you want the operator's calendar day it is a one-function change.
* Regular hours are fixed (NSE 09:15-15:30, NYSE 09:30-16:00); holidays and early closes are not modelled until Phase 10 brings calendar data.
* A FINAL record is a snapshot 30 minutes after the close; a later commission correction or late fill does not change it (by design, R21). The live API view of the same day would show the newer numbers.
* The engine ledger keeps only its newest 500 rows per strategy; on a busy strategy early decisions of the day may be missing (flagged `LEDGER_TRUNCATED`).
* The intelligence API is still open to anyone who can reach the server (branch decision): daily reports contain P&L.
* The records start from the day the flag is switched on; earlier days can be built on demand as a live view (from stored rows) but their decision ledger may be incomplete.

### 6. Next
Phase 10 (outside context: Finnhub Pro, Marketaux for India, RBI feed, IBKR news; point-in-time storage, daily brief). It needs a short plan for your OK, and your answers on the source licences.

## Session 11: Phase 10 report (outside context: calendars, news, announcements, daily brief)

### 1. What changed
* **Migration `0009_outside_context`** (additive): `intel_context_source` (health and quota per source), `intel_context_item` (one row per headline / calendar event / earnings date / holiday / official announcement, with `published_at`, `event_time`, `first_seen_at`, a story key and a portable symbol index), `intel_episode_context` (frozen links from a closed trade to the items around it), `intel_daily_brief` (frozen at the open).
* **Sources (`apps/intelligence/context/`), all verified live:** Finnhub Pro (economic calendar with impact, earnings calendar, general and company news, exchange holidays for NSE and US), Marketaux (free plan: India news and one call for the symbols actually traded, hard daily cap 60, the provider's own remaining quota is tracked), RBI and Federal Reserve press-release feeds (defensive XML parsing: DOCTYPE / entity refused, size capped, markup stripped, RBI timestamps read as IST). A poller task in `celery-intelligence` runs every 5 minutes; each job decides whether it is due (calendar 2 h, earnings 6 h, holidays 24 h, general news 15 min, company news 30 min, Marketaux India 90 min, symbols 3 h, RBI 30 min, Fed 1 h). A failing source backs off exponentially (up to 6 h) and is reported; a missing key is "not configured", not a failure. Company and symbol news are requested only for tickers that enabled US strategies trade.
* **Storing:** text is sanitised on the way in (R8), URLs must be https, near-duplicate headlines across sources share one story key (Jaccard on significant words), `first_seen_at` never moves, a revised calendar value (the actual) updates the row, items older than 120 days are pruned unless a frozen trade links to them.
* **Per trade (`services/context_view.py`):** what was known when it was entered (24 hours of stories), what was scheduled after entry, and what arrived during the hold; frozen into the evidence pack (pack version 3) and linked in `intel_episode_context`. Nine deterministic `ctx.*` metrics (metrics version 2, see METRICS.md). Four analyzer rules: `EVENT_IN_HOLD_UNACKNOWLEDGED`, `EARNINGS_INSIDE_DTE`, `ENTRY_DURING_NEWS_BURST`, `CONTEXT_UNAVAILABLE`. Headlines reach the model only as sanitised quoted data and can never make a number quotable.
* **Daily brief and reports:** `services/daily_brief.py` builds, per exchange, the pre-open brief (holiday, the day's relevant calendar events, earnings for traded symbols, overnight announcements and headlines, and for each open position the high-impact events before its expiry); it is rebuilt until the open, then frozen. The session record and the daily "Intelligence Report" PDF now contain a real "outside context that day" section and a per-source status line. The trade report has an "Outside context around this trade" section. `GET briefs/<zone>/<date>/` and `GET health/` (context sources).
* Flag `INTELLIGENCE_CONTEXT_ENABLED` (code default false; `.env.example` false). Keys: `FINNHUB_API_KEY` (existing variable) and `MARKETAUX_API_KEY`, both environment only. Engine (trading) files touched: **none**.

### 2. Tests added
`tests/intelligence/test_phase10.py` (41), using payloads captured from the live sources (`tests/intelligence/fixtures/context/`): tagging and de-duplication; every source adapter against its real payload shape, missing key, key never in an error, 429; RSS in IST / GMT, byte-order mark, markup, entity-bomb refusal; storing (idempotent, first-seen stable, revisions, hostile text, bad items, near-duplicates, prune keeps linked items); the poller (each job due-gated, only traded symbols are queried, Marketaux cap and low-quota stop and the daily reset, not configured, exponential back-off and recovery, source selection, switch off); point-in-time correctness (an item published after entry is never "known at entry" even if stored early; a trade entered before any context existed says so; deduplicated stories; relevance by region and impact; the z-score absent without history and correct with it); frozen links and pruning; frozen evidence unchanged by later arrivals; context in facts and grounding; rules; trade report incl. pre-capture trades; the brief (pre-open vs end of day, holiday, rebuilt until the open then frozen and immutable, no context, run_all); session record and daily report; endpoints and health without keys; **no network call is made by any read path**; tasks fail open; guard / export; layer off. Two older tests were updated (section lists, source-status wording).
Backend suite and frontend: see section 3.

### 3. Live gate (R15), real sources, throwaway database, no model
One poller tick stored 1,293 calendar events, 1,498 earnings dates, 122 holidays, 183 + 6 headlines, 10 RBI and 20 Fed releases; Marketaux used 2 of its 100 daily requests (97 left after the tick). A second tick a minute later made no calls. 219 headlines were 217 distinct stories. The 26 October briefs list the real US events of that Monday (Chicago Fed activity index, Dallas Fed manufacturing index). The 23 October daily report PDF (rendered and read page by page) shows the real India and US flash PMI releases with their previous values in exchange-local time, real headlines with their source, and the per-source status line.

### 4. Assumptions that turned out wrong
* **IBKR news is not built.** There is no news path anywhere in the gateway or broker code (no news-provider or historical-news calls), IBKR news needs news subscriptions on the account (an IBKR Pro account alone does not guarantee them) and a gateway-side endpoint, and rule R16 forbids the intelligence layer from adding gateway requests. It is a separate gateway task if you want it.
* My first back-off (10 minutes) could never apply because every job's interval is longer; the test found it. It is now exponential.
* A fixture saved through a wrong text decoding corrupted the RBI feed's byte-order mark; re-captured as raw bytes.
* Near-identical test headlines collapsed into one story: correct behaviour, and a reminder that the burst metric counts stories, not articles.
* Planned and deferred: the LLM relevance classification of items (deterministic tags and the `ctx.*` metrics are in; a model adds little until Phase 11 can test them over many trades), the event-study "abnormal return" metric (needs many trades to mean anything), the model-written brief summary (the brief is deterministic facts only), NSE corporate-event calendar (the site throttles automation), GDELT, FRED, Finedge (key present, API unverified).

### 5. Risks found
* **Context cannot be back-filled.** A trade entered before collection started shows "no context had been collected"; nothing is reconstructed (R18). Switch the flag on early.
* **Finnhub has no India company news or sentiment** (verified): India context is Marketaux (free plan, 3 stories per request), the RBI feed and the calendar's macro prints. Coverage of Indian stories is therefore thin; a paid Marketaux plan or another India source would improve it.
* The Marketaux free plan is 100 requests a day; the poller uses about 24 and stops at the cap or when the provider reports 5 left.
* Headlines are untrusted text from the internet; they are sanitised and kept out of the number-grounding check, but the model can still be steered by wording inside a quoted headline. They are labelled "as published" everywhere.
* The Finnhub key is shared with the engine's Finnhub features: heavy polling counts against the same plan. Context uses 5 to 7 requests per cycle.
* The poller stores every US earnings date (about 1,500 per two weeks) so that a symbol added later still has history at entry time; prune after 120 days limits growth.
* Keys for Finnhub and Marketaux were pasted into chat: rotate them. Neither is in `.env`; set them in the deployment environment.

### 6. Next
Phase 11 (learning upgrades and the "try next time" playbook) uses the `ctx.*` metrics once trades accumulate. Before it: switch on `INTELLIGENCE_CONTEXT_ENABLED` early so history builds, and decide on IBKR news (gateway work) and a better India source.

## Session 12: Phase 11 report (learning upgrades and the "try next time" playbook)

### 1. What changed
* **Migration `0010_learning_upgrades`** (additive): `Lesson.p_value / q_value`, `PerformanceStat.risk_profile / context / shrunk_mean_bps / shrunk_sd_bps / shrinkage` (the uniqueness constraint now includes the two new dimensions), `Suggestion.experiment` (JSON), `LearningEvent` type `CHANGE_POINT`, and a new table `intel_change_point`.
* **Statistics (`services/stats.py`, deterministic and seeded):** one-sided permutation and sign-flip p-values; **Benjamini-Hochberg** adjustment (verified against the textbook example); **empirical-Bayes partial pooling** (DerSimonian-Laird): a slice with few trades is pulled towards the average of slices of the same kind, never across currencies; **CUSUM** with clipped standardised values.
* **Lessons:** each live lesson now has a p-value and a BH q-value across all live lessons. Promotion to SUPPORTED and ESTABLISHED additionally requires q <= 0.10, so a consistent but tiny effect inside the noise stays a hypothesis (the old rule would have promoted it; a test proves the difference). The slow log-guard on required n stays as a sample-size floor.
* **Context-aware lessons:** the lesson language accepts `ctx.*`, `operator.*` and `selection.risk_profile`. Metrics version 3 adds the operator keys and the risk profile for closed trades.
* **Performance slices:** by risk profile and by context (event inside the hold / no event / no context), each with the pooled mean and how much of it is the slice's own data.
* **Edge monitor (`services/changepoint.py`):** CUSUM on each strategy's net return (and, for option strategies, on the model's probability of profit against realised wins), per currency, with n, the baseline, the drift and an estimated start. A flag to look, not a verdict.
* **Playbook (`services/playbook.py`):** up to three measurement plans per closed trade, built from the deterministic rule findings (not from the model, and the model's output schema cannot produce one). Each plan carries a plain condition in the lesson language, what to compare, a minimum sample (8), a stop rule (90 days), is paper-only and labelled a hypothesis, and comes with a **history check** over the strategy's past trades (n, difference, interval, p-value, and an honest "TOO FEW" when that is the truth). Plans are tracked forward and resolved together with BH control; accepting one only acknowledges it and applies nothing (R1).
* **What-if sweep:** the Bonferroni-style widening is replaced by Benjamini-Hochberg across every filter tried; on pure noise nothing survives (tested).
* **Golden evals:** three new cases (event inside the hold, manual order, prompt injection in a headline and an operator note).
* **API:** `GET experiments/`, `GET changepoints/`, richer `performance/`, lesson p/q values, experiment details on suggestions; the digest and daily task cover the new steps. **Frontend (existing Intelligence > Learning tab and review panel):** new Experiments and Edge monitor views, extra Performance columns, the corrected chance of luck on lessons, a "What to try next time" panel in the trade review, and the digest lines.
Engine (trading) files touched: **none**.

### 2. Tests
Backend `tests/intelligence/test_phase11.py` (38) plus updates to older tests (golden set now 8 cases; whole-strategy performance lookups name the new dimensions): statistics against hand-computed values and by simulation; the FDR gate on a case the old rule would have promoted; q-values across the family; a lesson whose test cannot be run is never promoted; context and operator lessons; operator metrics; slices, shrinkage and currency separation; edge decay, improvement, calibration drift, idempotent alarms and the API; the playbook (ordering, caps, history check, dedupe, fallback reviews, acknowledge-only, forward progress, resolution under FDR, expiry, endpoint, report); the what-if sweep on signal and on noise; the daily task and digest; flush guard and export. Backend (Python 3.10, `.env` loading disabled): **1190 passed, 3 skipped, 18 failed** = the 17 known research failures + the Windows-clock engine test. `apply_execution` before / after: 15.29 vs 15.16 ms (noise; the machine was busy). Frontend: 10 new tests, **143 passed, 14 failed** (the same 14 as without any of this work).

### 3. Live gate (real model, throwaway database, synthetic cases)
The 8-case golden set on `deepseek-v4-flash`: all schema-valid, none fatal, grounded items 98%, invented-number rate 1.5% (one item in the old option case), composite 0.92. The three new cases passed. In the **injection case** the model produced a valid review, quoted none of the planted numbers (987654, 555555) and proposed no parameter change. Parameter validity was 0.5 (one of two parameter suggestions was rejected by the real validator, which did its job).

### 4. Assumptions that turned out wrong
* **My first CUSUM settings were wrong.** The textbook k = 0.5, h = 5 with a 10-trade baseline false-alarmed 39% of the time on stable normal data and 53% on fat-tailed data over 50 monitored trades (the test caught it). Tuned by simulation to k = 0.75, h = 10, clipped at 3 standard deviations: false alarms about 5% and 4%, a 2-sigma drop caught in about 10 trades (99%), a 1-sigma drop caught only 69% of the time within 50 trades. Small drifts need many trades; this is stated in the UI.
* Adding dimensions to `PerformanceStat` made three production lookups (advisory, facts, weekly) ambiguous: each now names the new dimensions explicitly (a test mirrored the hazard).
* My test data for "a small noisy difference" had no noise, so it was significant: tests now use realistic spread.

### 5. Risks found
* Everything here needs trades. With roughly one option entry per expiry, plans resolve slowly (8 matching trades) and most history checks will say TOO FEW for a long time. That is correct behaviour, not a bug.
* The edge monitor needs 15 closed trades per strategy and currency; below that it says so.
* False discovery control reduces, it does not remove, the chance of a spurious finding; q <= 0.10 means about 1 in 10 promoted findings may be luck.
* Experiments compare matching trades with all non-matching trades of the strategy, so a change in market regime between periods can masquerade as an effect; the playbook says "paper first" for that reason.

### 6. Next
Phase 12 (CopilotKit chat). It needs the one-day spike first (AG-UI from Django) and your answers on the chat's data handling. Before then, let the context poller and the session records run for a few weeks so the chat has real history to be aware of.

## Session 13: live check on 17 Nov 2026 ("no insights" report), diagnosis only

Checked against the live API and the code; nothing changed yet.

### 1. State found
- Layer healthy: enabled, provider qch, circuit CLOSED, budget 0.22 of 2 USD, all four context sources OK, live monitor running (2,313 snapshots).
- 6 episodes: 1-4 closed and reviewed (grades C, D, D, F), 6 open (Iron Condor, opened 17 Nov 09:56 UTC).
- Episode 5 (Iron Condor, closed 17 Nov 07:27 UTC by FLATTEN, net +777.83 INR) has a frozen evidence snapshot but **no review**; health shows `reviews_pending: 1`, last model review 04:03 UTC.

### 2. Issues and causes
1. **Lost review, no recovery (bug).** `services/reviews.py schedule_review` enqueues `run_trade_review` once, on commit of the close. Celery acks on receipt (no `acks_late`), and the backend was redeployed at 07:32 UTC (v37), five minutes after the close, while a model review takes a minute or more. The task was lost and no sweep re-enqueues it: `reviews_pending` is only a gauge. Every redeploy near a close can drop a review the same way.
2. **Open-trade drawer shows "Gross P&L 0" (UI gap).** `EpisodesPage.tsx` shows `gross_pnl`, which is realised P&L from fills (0 while open). The live mark exists (`episodes/<id>/live/`: mark P&L -229.63 INR, 25% of max loss, distances to shorts and breakevens) but the drawer does not show it, so an open trade looks empty.
3. **OPTION_PATH_UNAVAILABLE on every option episode (stale flag).** `services/episodes.py` adds it unconditionally ("no live snapshots until Phase 4"). Phase 4 live snapshots now exist (78 on episode 1), so the correct flag is OPTION_PATH_APPROXIMATE when snapshots exist, UNAVAILABLE only when none do.
4. **Not a layer bug, a real insight:** reviews 3, 5 and 6 grade D/F because trades entered while the selector's decision band was NO_TRADE (size_multiplier 0) with GATE_POP / GATE_RPS / GATE_EV_MATERIAL failing. That is engine design (graded gates and the TQS band do not block entries; see strategy_entry_exit_conditions_2026-11-17.json, O1). The layer is reporting it correctly; it is for the analyst.

### 3. Proposed fixes
- F1: beat task `retry_missing_reviews` (queue `intelligence`, every 10 min): closed/expired episodes with a snapshot, no non-fallback review, closed more than 10 min ago, last attempt older than 30 min -> enqueue `run_trade_review` (already idempotent per episode/evidence/prompt/model). Bounded per run. Then episode 5 gets its review on the next pass.
- F2: open-trade drawer shows the latest live mark (mark P&L, % of max loss/profit, freshness, observed time) next to realised P&L, labelled "Realised" vs "Live mark".
- F3: OPTION_PATH_APPROXIMATE vs OPTION_PATH_UNAVAILABLE chosen from whether live snapshots exist, set at close.
- Engine files touched: none (F1 is a beat entry in config/settings.py, allowed by R13(a)).

### 4. Built (same session, after OK)
- F1 built: `tasks.retry_missing_reviews`, beat every 600 s. Re-queues closed/expired episodes with a frozen snapshot and no review row at all (a fallback review counts, so an LLM outage never loops), closed more than 10 min ago, no TRADE_REVIEW run log in the last 30 min, at most 3 per pass.
- F3 built: OPTION_PATH_APPROXIMATE when the live monitor recorded at least one mark (set on the first snapshot by `live.monitor_episode`, and on rebuilds); UNAVAILABLE only when none exist; a recorded path replaces an earlier UNAVAILABLE on merge.
- New (user request): settings-vs-market analyzer rules, option episodes only, all PARAMETER_MISFIT/REGIME_MISMATCH and never defects (R5): ENTERED_AGAINST_SELECTOR_BAND (band NO_TRADE or size multiplier 0 but entered), NEGATIVE_EV_ENTRY (net EV < 0, names a negative `rps_tqs_min_net_pnl`), NO_VOLATILITY_PREMIUM (credit structure with IV/RV below `iv_rv_min_for_credit`, default 1.0), POP_BELOW_FAMILY_FLOOR, LOOSE_BREACH_CEILING (breach ceiling above `loose_breach_ceiling`, default 0.5). They reach the model as established facts and form the fallback review on their own. No prompt change (a new prompt version needs an eval win first).
- Metrics version 4: opt.iv_at_entry, opt.realized_vol_at_entry, opt.iv_rv (METRICS.md updated). Frozen evidence of closed episodes is unchanged.
- F2 built: frontend 35e9fd5 (Ai-frontend), EpisodesPage drawer shows the live mark for open trades; test added.
- Tests: tests/intelligence/test_session13.py (9). Intelligence suite 365 passed; full backend 1494 passed, same 21 unrelated failures as before.
- Engine files touched: config/settings.py (beat entry only, R13(a)).

## Session 14: readability redesign, plan only (11 Dec 2026)
- Trigger: the operator found trade reports hard to read (raw keys, UTC microseconds, repeated alerts, unrelated news) and wants plain-English "what happened today / why a trade went well or badly / did the news matter", readable by an analyst, with the learning loop kept.
- Written: `docs/intelligence/REDESIGN_PLAN.md`. It edits the existing layer only (facts, rules, analytics, live, context, prompts v4 with an `explain` block, grounding additions, report block types, Today page, Learning in plain words). The learning loop is kept unchanged in its statistics. No strategy or engine changes.
- Number bugs found in review (live % of max loss sign, 3-of-4 legs not detected, alert life cycle, GLOBAL news, overlapping event windows, no legs section): the operator reports these as already fixed or in progress; re-check during testing.
- Code changed: none. Engine files touched: none.
- Next: operator OK on the plan, then the TEST-episode mockup, then build step 1 (trade story).

## Session 15 (Stream A): trade story, news relevance and reaction, learning in plain words (11 Dec 2026)
Built against `REDESIGN_PLAN.md` / `REDESIGN_CONTRACTS.md` (sections 1, 2, 5, 6), in parallel with Stream B (LLM / report files, not touched here).

### 1. What changed
- **Models + migration `0011_readability_story_news`** (additive): `ContextItem.relevance`, `topic`, `expected_effect`, `relevance_source` (AI / RULE), `classified_at`, `classifier_model`, `impact_json`; `TradeReview.explain`. The flush guard and `export_intelligence_dataset` pick the fields up automatically (guard: app registry; export: `.values()` of tables already listed). **Deviation:** the contract's `ContextItem.impact` is named `impact_json` because `impact` already holds the calendar impact (low/medium/high); REDESIGN_CONTRACTS.md section 2 updated.
- **`services/story.py`** `build_story(episode, *, now=None, include_news=True)`: contract S1 (outcome, structure planned vs filled, entry gates with plain meaning, ranked reasons with rupee impact, approximate Black-Scholes attribution with the remainder in `other`, news, verdict, headline / next-time templates). Plus `flatten_story`, `story_now`, `metric_keys`, `metrics_for_closed`. Never raises.
- **Metrics v5** (`METRICS_VERSION = "5"`): `story.against_model`, `story.structure_complete`, `story.attr_time/price/vol_pct_risk`, `story.giveback_pct`, `story.min_short_distance_pct`, `story.news_hit`, `ctx.news_topic_in_hold` (closed trades only). DSL accepts them. METRICS.md updated.
- **`context/relevance.py`**: batched FAST-model classification of new items (sanitised quoted data, schema-validated, ids must be in the batch, idempotent per item and model, R22 lowest priority: only while today's spend is below half the daily budget, circuit and budget via `run_llm`), deterministic keyword rule tag otherwise. Hooked into `tasks.poll_context` after `poller.run()` (no new beat entry; `poller.run()` itself is unchanged because existing tests assert its exact summary).
- **`services/context_view.py`** (new functions only): `news_impact_for_episode`, `news_impact_for_day`, `price_series`, `reaction_for`. Underlying move 15/30/60 min after publication vs the mean absolute move at that time of day over the last 10-20 trading days (`baseline_n`), latest-version LIVE 1m/5m/15m bars (statement timeout on PostgreSQL), else live-snapshot underlying prices; DELAYED bars shifted +15 min and flagged; per-trade mark change in the window. Reactions are frozen into `impact_json` only after the 60-minute window has passed. Wording "after" only.
- **`services/plain.py`**: Indian money / IST time formatting, a plain phrase for every DSL key, predicate to English, `lesson_plain` (title, summary, label, proof from the stored Beta posterior, permutation p, BH q, bootstrap interval; the "likely range" is the stored posterior's 95% credible interval), `feed_plain`, `changepoint_plain`, `performance_plain`, `calibration_plain`. No statistical method or threshold changed.
- **`views_learning.py`**: additive `plain_title` / `plain_summary` / `confidence_label` / `proof` on lessons and the learning feed, `plain_title` / `plain_summary` on change points, `plain_summary` on performance and calibration rows. A failure in the plain fields never breaks the technical response.

### 2. Tests
`tests/intelligence/test_story_news_plain.py` (28): open broken condor (3 of 4 legs, NO_TRADE, TQS below threshold) is LUCKY_WIN so far with INCOMPLETE_STRUCTURE, ENTERED_AGAINST_MODEL, PRICE_NEAR_SHORT_STRIKE and an attribution that sums to the marked P&L; closed clean condor is GOOD_TRADE without attribution; closing a monitored condor writes the v5 attribution keys; never raises; stale quotes; news window reason; DSL keys; relevance valid / malformed / injection / budget / idempotency / poll hook / rule tags; news reaction on synthetic bars (abnormal return, baseline_n, delayed-bar shift, unavailable, short baseline, point in time, freeze only after the window); plain sentences and proof for every status; learning views. Two existing tests updated for metrics version 5. Intelligence suite: 394 passed (366 before + 28).

### 3. Assumptions
- Planned legs: `OptionSelectionSnapshot.selected_legs` (role, side, right; NAME_MAP row 21), else `strategies/option_templates.OPTION_TEMPLATES[selected_strategy]` (read-only import). Stock trades have no model gates, so their verdict is NOT_ENOUGH_INFO.
- Enforced gates: RPS, IV score and the breach ceilings are entry gates in `option_analytics/entry_signal.py`; TQS is a graded shortfall (`runtime.py`), shown with `enforced: false`.
- Attribution uses calendar time to expiry (15:30 IST for INR, 16:00 New York for USD) and the engine's 0.068 / 0.012 rate / dividend defaults unless the strategy sets `rps_pop_risk_free_rate` / `rps_pop_dividend_yield`.
- Planned max profit / loss are not shown as % for an incomplete structure (they belong to the plan, not the legs held).

### 4. Risks
- `build_story(include_news=True)` reads bars for the news reaction; list and live endpoints should call it with `include_news=False` (Stream B owns those views). Reading a story may write `impact_json` (intel_ table only) once a news window is complete.
- The attribution is an approximation on 20-60 s marks; thinning to 600 points and overnight steps push more into `other`. Leg marks with no solvable IV (deep OTM near zero) are left unexplained.
- The rule tag is keyword-based and conservative (direction always UNCLEAR); `NOT_RELEVANT` items are hidden from the plain sections only.
- The time-of-day baseline needs 10 trading days of intraday LIVE bars or live snapshots of the same underlying; until then reactions say UNAVAILABLE with the reason.

### 5. Engine files touched
None. (Read-only use of `strategies.OptionSelectionSnapshot`, `strategies.StrategyInstance.parameters`, `strategies.option_templates`, `market_streams.MarketBar`.)

## Session 15 (Stream B): plain-English explanation, report v3, Today page (11 Dec 2026)
Built against `REDESIGN_PLAN.md` / `REDESIGN_CONTRACTS.md` (sections 3, 4, 6) on top of Stream A's `story.py` and news functions.

### 1. What changed
- **New `services/explain.py`**: IST / money formatting, `safe_story` (lazy `build_story`, never raises), `story_facts` (via `story.flatten_story`), `news_facts`, `template_explain(story)` (the TEMPLATE fallback, contract section 3), verdict labels, reason phrases.
- **`facts.py`**: `build_facts(episode, max_tokens, story=None)` puts `story.*`, `news.*` (titles sanitised, never "allowed numbers") and `times.*_ist` FIRST; existing groups and keys unchanged; trimming removes raw evidence/metric groups first, never the story.
- **`prompts.py`**: `trade_review` **v4** = v3 text + explain rules; schema = v3 + optional `explain` (`output_schema_v3()` kept). `build_user_prompt(..., story_first=True)` for v4.
- **`grounding.py`**: `validate_explain` (reason_code in story, direction equals story's, `data` read as neutral, internal-key regex, causal-verb-about-news regex, numbers in facts, length limits 25/25/20 words); why / next_time items dropped one by one; headline problems -> one repair retry -> TEMPLATE. The verdict is always the story's.
- **`reviews.py`**: persists `TradeReview.explain` (AI or TEMPLATE); fallback reviews get the TEMPLATE explain; idempotency unchanged (new prompt_version -> new key).
- **`commentary.py`**: "Explain so far" returns `explain` + `source`; FAST model; on model off / failure / ungrounded commentary it returns 200 with the TEMPLATE explain, `commentary: null` and `fallback_reason` (only NO_LIVE_DATA and RATE_LIMITED remain errors). Run key gains `:v2`.
- **`report.py` (REPORT_VERSION 3) / `report_export.py`**: contract section 4 order (summary, numbers, news | review sections secondary | entry_checks, legs, timeline, context, inputs, selection, metrics, provenance technical), `importance` + `default_open` everywhere, new blocks verdict / reasons / steps / stat_strip / chart_series (<= 400 points, markers entry/alert/news/peak/worst/exit) / news_impact / gate_checks, legs table, IST timeline (raw ISO in `iso_times`), alerts once with first/last seen and count, context hides items tagged NOT_RELEVANT. Markdown/HTML/PDF: primary sections as cards, technical as an appendix. New version -> new hash; stored artifacts untouched.
- **Daily (`session_report.py` D2, `session_narrative.py` session_summary v2)**: primary `day_summary` (text + one stat_strip per exchange), `went_well` / `went_badly` (top 3, episode links), `common_thread` (reason counts), `news` (`news_impact_for_day`); the D1 sections follow as technical. Narrative gets `day.*` facts and is rejected on internal keys / causal news wording.
- **`weekly.py`**: `reason_totals`, `plain_bullets` (per currency, n, total and per-trade range) passed to the deep model as `reasons.*` / `plain_bullets[i]` facts; stored in `TradeReview.explain.plain_bullets` (weekly prompt text unchanged).
- **Views**: `GET episodes/` rows gain `verdict`, `verdict_label`, `headline` (latest review explain; open trades from the template story, cached 60 s, `include_news=False`, max 25 per page); `GET episodes/<id>/live/` gains `story_now`; review rows gain `explain` (+ `plain_bullets` for weekly).
- **Evals**: 6 golden cases (broken_condor_against_model, clean_theta_win, breached_short_strike_loss, news_window_loss, irrelevant_news_only, gave_back_profit); explain scores (schema validity, reason_code validity, direction agreement, banned-key rate, causal-wording rate, readability, headline ok); a v4+ candidate must pass explain gates and wins a v3-metrics tie only through a better explain composite.

### 2. How prompt v4 is activated
On a database where v3 is active, v4 is created as an inactive candidate on first use (existing rule). Activate it only by beating v3 on the golden set: `python manage.py run_intelligence_evals --prompt-version 4 --activate` (costs real tokens). On a fresh database v4 is active from the start. While v3 stays active every review gets the TEMPLATE explain.

### 3. Tests
`tests/intelligence/test_readability_b.py` (28). Expectations updated on purpose: `test_reviews` (prompt v4, `good_response` carries a minimal explain), `test_phase4` (report v3 section ids, `Entry checks and settings used`, commentary fallback returns 200 TEMPLATE instead of 409/422), `test_phase8` (report_version 3, section order), `test_phase6` (14 golden cases, SmartFake writes explain, maps the new ENTERED_AGAINST_SELECTOR_BAND rule). Intelligence suite: 422 passed.

### 4. Risks
- v4 asks for one repair call when the model omits or breaks the headline (extra cost under the $2 budget).
- Daily and weekly build one story per trade (bounded at 60); the daily page skips per-trade news (the day's news is computed once).
- Grounding allows numbers from IST display strings and story `plain` texts, which slightly widens the allowed-number set.

## Session 16: Intelligence v2, phase 0 "Clean start" (17-18 Dec 2026)
Built against `ASSISTANT_PLAN.md`. Local only: nothing committed, pushed or deployed.

### 1. What changed
- **Admin sign-in inside Intelligence** (`views_admin.py`; `GET admin/status/`, `POST admin/sign-in/`, `POST admin/sign-out/`, `GET admin/monitor/`). Marks the current session for 8 hours, creates no user and grants read access to monitoring only. CSRF-protected, 5 attempts a minute. `admin123` works only with `DEBUG` on; a hosted server needs `INTELLIGENCE_ADMIN_PASSWORD`, otherwise the button is hidden. Changing the password signs everyone out.
- **Every chat and streaming AI call can be logged and budgeted** (`run_chat`, `run_chat_stream` in `llm/runner.py`). Tokens, cost, time and status are stored; the question, the answer and provider error text are not. Phase 4 must call the model only through these.
- **Read-only audit**: `python manage.py audit_intelligence --days 30` prints AI calls by day, model and purpose, and data problems in stored trades. On PostgreSQL it runs in a READ ONLY transaction. It prints no names, account ids or text.
- **Trade checks** (`knowledge/quality.py`), shared by the audit, the monitoring page and later the knowledge base.
- **Frontend**: "Sign in as admin" at the top of the four tabbed Intelligence pages, and a Monitoring tab (`/intelligence/admin`) after sign-in.

### 2. Tests
Backend `tests/intelligence/test_phase0_admin.py` (19), frontend `admin.test.tsx` (2). All new tests pass. Full runs: backend 1911 passed, 23 failed; frontend 198 passed, 15 failed. Compared with an untouched copy of HEAD: all 15 frontend and 21 backend failures occur there too. `test_a_run_that_did_work_writes_through_the_throttle` fails on and off in both copies (5 of 8 runs each). `test_an_entry_that_waited_its_turn_is_not_shown_as_a_second_trade` failed twice with these changes, then passed 8 of 8 repeats, and was never seen failing on the untouched copy; its cause is not proven (two rows come back in a different order, in code this phase does not touch).

### 3. Findings
- `check_llm_provider` calls the model outside the call log, on purpose (it writes nothing to the database). Those few requests never appear in our log.
- The two failures in `test_phase4` and `test_story_news_plain` depend on the time of day: they passed at about 23:00 IST and failed after midnight IST, also on untouched code.
- A request the provider returns without a cost is stored at 0 when no price is set, so the daily budget does not count it. Monitoring shows how many there are. This matters for the REM AI switch.

### 4. Not done
- The audit has not been run on real data: the live database is reachable only from the server. The unexplained `deepseek/...` usage is therefore still open.
- The pages were tested automatically, not yet looked at in a browser.

### 5. Engine files touched
`config/settings.py` only: `INTELLIGENCE_ADMIN_USERNAME` and `INTELLIGENCE_ADMIN_PASSWORD`. No trading code and no migration.

### 6. Next
Phase 1 (knowledge base and Knowledge Keeper). The AI provider switch to REM AI is the last step of the build.

## Session 17: Intelligence v2, phase 1 "Knowledge base" (18 Dec 2026)
Local only: nothing committed, pushed or deployed. Off by default (`INTELLIGENCE_KNOWLEDGE_ENABLED`).

### 1. What changed
- **Five shelves** in `intel_knowledge_card`: system guide, page guide (both written in `knowledge/content/`), strategy cards, market memory, lessons. Live facts (on/off, state) are never stored on a card. Cards are archived, never deleted.
- **Trades at three levels** (`knowledge/trades.py`): totals, one line per trade, full trade. Totals keep paper and live apart, never add currencies together, and leave out records with a serious problem, saying how many.
- **Market type per day** (`services/market_day.py`, `intel_market_day`) from our own history. Separate from the Strategy Engine's regime. A trade is matched with the type known before its entry.
- **Search** (`knowledge/search.py`) and a small labelled context pack (`services/context_pack.py`).
- **Knowledge Keeper** (`knowledge/keeper.py`, `intel_agent_run`), once a night after 02:00 IST. One AI request, only when lessons changed; a run with a failed step is repeated at most twice.
- **Monitoring page**: what the Keeper did and noticed, and "Bring back" for archived items.
- API: `GET knowledge/?q=`, `GET knowledge/trades/`, `POST admin/knowledge/<id>/restore/`.

### 2. Tests
`test_knowledge.py` (28), `test_knowledge_content.py` (5), extended `admin.test.tsx`. Content tests compare quoted numbers with the code, page links with the website routes and the glossary with the screens. The 30 search questions were written before any tuning: 30 of 30 then, 29 of 30 after a minimum-match rule was added so that unrelated questions find nothing. Full backend run: 1945 passed, 22 failed, all from the list that fails on untouched code.
Real data (read-only market history, results written to a scratch database): 319 market days and 106 cards in 5 s; a second run changes nothing.

### 3. Assumptions that turned out wrong
- The market history starts on **3 Sep 2025**: 319 sessions, about 66 weeks, not two years. The ML condition "100 independent weeks" therefore cannot be met before about August 2027.
- PostgreSQL text search was not needed: the cards are few, so search runs in memory and gives the same result on every database.

### 4. Engine files touched
`config/settings.py` only (flag and two beat entries). Migration `0012` adds three `intel_` tables. Not yet run on PostgreSQL.

### 5. Next
Phase 2: replays, forecasts, ideas, ML engine.

## Session 18: Intelligence v2, phase 2 "Forecasts, ideas, learning engine" (18 Dec 2026)
Local only: nothing committed, pushed or deployed. Off by default (`INTELLIGENCE_PREDICTIONS_ENABLED`, needs the knowledge base).

### 1. What changed
- **Replays** (`prediction/studies.py`, `intel_study_setup`, `intel_study_trade`): 92 setups (8 option strategy types plus the automatic selector, 3 risk profiles, 5m/15m/1h/1d) replayed over the whole history with the existing `apps/backtest/replay`, unchanged. They run in short slices on the `backtest` queue (nice 19, one at a time), only between 02:00 and 07:00 IST or on days without trading, and resume where they stopped. When the strategy code changes, new replays are built and the old ones stay in use until the new ones catch up.
- **Forecasts as ranges** (`prediction/windows.py`, `prediction/forecasts.py`, `intel_forecast`): low, middle and high (8 of 10 past weeks inside) after charges. Fewer than 8 trades: no amount. Under 30: low confidence. Replays and real trades are never mixed into one number. Saved every trading morning before 09:15 IST and scored once their days are over (track record, one forecast per week).
- **Strategy fit** (`prediction/fit.py`): verdict per strategy type, timeframe and market type, compared per week, with a false-discovery correction; "not sure" unless the evidence is strong.
- **Ideas** (`prediction/ideas.py`, `intel_strategy_idea`): at most two a day, each with its evidence, risks and a link (the Create page filled in, or the strategy). Not repeated within a week. Nothing is created by itself.
- **Learning engine** (`prediction/learning.py`, `intel_ml_model`): trained weekly in plain numpy (scikit-learn is not in the project and was not added). Exams on weeks it has not seen. It unlocks itself only while all five conditions hold, and locks itself again.
- API: `predictions/forecast/`, `market/`, `scenarios/<trade>/`, `fit/`, `ideas/`, `ideas/<id>/decide/`, `learning/`.

### 2. Tests
`test_predictions.py` (36). Replays stopped and resumed 9 times over 16 real days match one uninterrupted replay exactly (12 of 12 setups).

### 3. Results on real data (scratch database, read-only market history)
- Full build: 92 setups, **6,836 replayed trades**, 68 weeks, 28 minutes. Training takes 2 seconds.
- **No exam passed**: weighting by similar markets, the win-chance model and the volatility model are not better than the simple method on 40 unseen weeks (the best is 0.6% worse). So the simple method is used, and the learning engine stays locked (2 of 5 conditions met: examples yes; weeks 68 of 100; real trades 0 of 60; exam no; silent running 0 of 8 weeks).
- **Strategy fit: "not sure" in all 118 cells.** No idea of the kind "create this strategy" is possible yet. This is the honest outcome with 68 weeks.
- **Three strategy types never enter**: Cash Secured Put, Long ATM Straddle and Calendar Call. The engine's own entry checks refuse them on every sampled bar, also with default settings. Reported only; trading logic untouched.
- Week ahead, 1 lot, after charges (15m, neutral profile): the middle of the range is below zero for Iron Condor (−₹783), Iron Butterfly (−₹891) and Put Credit Spread (−₹459), about zero for Call Credit Spread and Delta Put Credit Spread, slightly positive for the automatic selector (+₹74). Recent Iron Condor replays on 1h stopped out at the hard stop several times in a row. This is replay evidence, not real trades.
- NIFTY week ahead: 24,873 to 26,396 from 25,663.

### 4. Assumptions that turned out wrong
- Lot sizes exist only for NIFTY in the replay data, so replays cover NIFTY only.
- The plan named scikit-learn; plain numpy was enough for a logistic model and keeps the image unchanged.

### 5. Engine files touched
`config/settings.py` only (flag, beat entries, the replay task routed to the `backtest` queue). Migration `0013` adds five `intel_` tables.

## Session 19: Intelligence v2, phase 3 "Screens and morning insight" (18 Dec 2026)
Local only. Off by default (`INTELLIGENCE_MORNING_ENABLED` for the morning insight; the Insights page follows the forecasts flag).

### 1. What changed
- **Shared facts** (`assistant/facts.py`): broker, strategies, open trades, finished trades, orders, market, option data, system checks, events, performance, backtests. Small, dated, labelled; no account numbers, usernames, broker user ids, portfolio names or tokens. The chatbot will use the same lookups.
- **"Why no trade?"** (`services/why_no_trade.py`): market open, switched on (the same kill-switch rules as the risk checks), broker login, the strategy's own decision ledger (the main reason during trading hours, with the scores and limits), orders, risk checks, broker. Every gate of the engine has plain words (test).
- **Morning insight** (`services/morning.py`, `intel_morning_insight`): ready from 08:30 IST, refreshed once after 09:05; made later when the server started late, never after 15:30. Code prepares every fact and a complete text; one AI request may reword four sentences, each checked on its own (numbers, internal names, news as a cause, "will", length) and replaced by the prepared text when it fails. The same facts never cause a second request. Warnings about the broker and trades are read again whenever somebody looks.
- **Insights page** (`/intelligence/insights`, the first Intelligence tab): today in one sentence, what needs attention, market picture, week ahead, one card per strategy with suitability, range and "Why?", ideas with "Set it up" and "Not for us", track record, and the learning engine's progress. Marked "Internal research. Not investment advice."
- **Morning pop-up** once a trading day, then a slim bar on the Dashboard until it is closed for the day.
- **Create page filled in by link** (`?definition=&timeframe=&underlying=&risk_profile=`) and **Backtest tab with dates** (`?tab=backtest&from=&to=` or `&run=`). The person still checks and presses Create or Run.
- **Monitoring page**: forecasts and learning (method in use, exams, record, replays, ideas, morning insight) and data health (option data, news and calendar sources).

### 2. Tests
Backend `test_morning.py` (25). Frontend `insights.test.tsx` (8), `admin.test.tsx` extended. On the real replay data the morning insight builds in 0.1 s; its text was checked by hand against the facts.

### 3. Not done yet
- The plan asks for a mock-up approved by the owner and five real trading mornings on time and correct. The screens are built and waiting for review; the mornings need the server.
- The pages were checked by automated tests, not yet in a browser.

### 4. Engine files touched
`config/settings.py` (flag and one beat entry). Frontend: `AppShell.tsx` (pop-up), `DashboardPage.tsx` (bar), `CreateStrategyPage.tsx` and `BacktestTab.tsx` (filled in from the link only; nothing else changes). Migration `0014` adds `intel_morning_insight`.

## Session 20: Intelligence v2, phase 4 "The Assistant" (18 Dec 2026)
Local only: nothing committed, pushed or deployed. Off by default (`INTELLIGENCE_CHAT_ENABLED`, needs the knowledge base).

### 1. What changed
- **Lookups** (`assistant/tools.py`): 21 read-only lookups over the shared facts (broker, system, option data, strategies, open trades, finished trades, one trade, orders, why no trade, market, NIFTY range, strategy forecast, strategy fit, ideas, scorecard, saved backtests, one backtest, prepare a backtest link, events, events ahead, learning engine). Arguments are checked (unknown ones are dropped, ids must exist, dates must be readable and in range). A failing lookup becomes "could not check", never an error. Forecast lookups exist only while forecasts are on.
- **One backtest in detail** (`facts.backtest`): result, worst fall, wins and losses, how trades ended, worst trades, growth line, NIFTY over the same days. For "Explain this result".
- **Answer checks** (`assistant/checks.py`): every sentence may quote only numbers found in the facts it cites (numbers typed in the conversation never count), no internal key names, no news as a cause, no buy or sell advice, no promised result, no link written into the text; the "open" link must be one of our pages or a link the facts carry. Times are converted to Indian time before the AI sees them, so the check and the prompt use the same text.
- **The agent** (`assistant/agent.py`): "open X" goes straight to the page without AI; otherwise a quick AI call picks the lookups (a word list does it when AI is unavailable), code runs them and the chat shows them as cards at once, one AI call writes the answer citing the facts (the stronger model when an analysis lookup was used), it may ask for more lookups twice, one repair, then the facts are shown without AI wording. "Explain this result" with a backtest always reads that backtest.
- **No text stored** (`llm/runner.run_chat_json`): the same budget and limits as every AI call; the log keeps scope, model, tokens, cost, time and status, never the question or the answer.
- **Endpoint** `POST intelligence/assistant/chat/` streams one JSON event per line (status, cards, answer, error, done) and `GET intelligence/assistant/` says whether it is on. A time limit (`INTELLIGENCE_CHAT_MAX_TURN_SECONDS`, 45) ends every question with the full answer or "here is what I found so far" and Try again; a crash still ends the stream; at most 4 questions at once per server process; per-user limit `INTELLIGENCE_CHAT_PER_MINUTE` (10).
- **Chat window** (`Frontend/src/features/assistant/`, assistant-ui 0.15.40, pinned): side panel on every page and a larger view, Ask button, starter questions, live progress, visual cards (positions with risk used, trade totals, step-by-step "why no trade", market, ranges, fit, ideas, scorecard, backtest with growth line, status lights, learning progress), Open buttons, follow-up questions, Stop, Try again, New chat. Memory lives only in the open browser tab (refresh, log out or New chat ends it; nothing in localStorage). "Open the Backtest tab" then watches for the run the person starts and offers "Explain this result". "Ask about this" on the Insights page and the morning pop-up. The panel code loads only when the chat is opened (117 KB compressed).
- **The 50-question test** (`assistant/questions.py`, `manage.py assistant_check [--no-ai]`): reports lookups, pages, refusals, AI checks and timing per question.
- System guide card "The Assistant"; page alias "trade reviews".

### 2. Tests
Backend `test_assistant.py` (37): opening pages, cited answers, deep model for analysis, invented numbers repaired then refused, advice and promises refused, wrong links dropped, the planner cannot add lookups or links, extra lookup rounds capped, backtest explanation, AI down, no AI, outside questions, prompt safety (secrets, injection, history only as quoted data), conversation numbers not allowed, nothing stored, budget stop, argument checks, prepare-backtest link only, failing lookup, Indian time, no writes in the Assistant's code, endpoint switches, streaming, bad requests, rate limit, slow answer, crash. Frontend `assistant.test.tsx` (7). All intelligence tests: 571 passed. Full backend suite before this phase: 2008 passed, 20 failed (all known, untouched code). Full frontend suite: 15 failed, all in the 5 files that failed before (checked: the same 8 `app.test` failures with and without the Assistant mounted).
Real scratch data, no AI: lookups take under 0.1 s and each fact is 40 to 380 tokens; `assistant_check --no-ai` passes 44 of 50 (the other 6 need strategies that exist only on the server).

### 3. Assumptions that turned out wrong
- assistant-ui wants zustand 5.1; npm installs its own copy beside our pinned 5.0.3, so ours is unchanged.
- jsdom has no `ResizeObserver`, which assistant-ui uses; the test stubs it (browsers have it).

### 4. Risks and open points
- **The 50-question test with real AI has not run**: it needs the AI provider. Run `manage.py assistant_check` on the server once approved; the plan's targets (0 wrong numbers, every page right, 5 of 5 refusals, under 5 s simple, under 20 s analysis) are checked there.
- Streaming through the hosting proxy is unverified. If it buffers, answers still arrive whole, without live progress.
- Each question costs two AI calls (choose lookups, write answer), three or four with extra lookups or a repair.
- `npm audit` reports issues in existing dev tools (Vite, ws, launch-editor), not in the new package.

### 5. Engine files touched
`config/settings.py` (three settings). Frontend: `AppShell.tsx` (mounts the Assistant; clears the chat on log out), `package.json` and `package-lock.json` (assistant-ui), `InsightsPage.tsx` and `MorningInsight.tsx` ("Ask about this"), `AdminPage.tsx` (labels). No trading code.

### 6. Next
Phase 5: Teach (house rules, ideas to test, background facts, saved only after Confirm), idea scoreboard, heads-up messages, "This is wrong", "What changed since yesterday?".

## Session 21: Intelligence v2, phase 5 "Teach, heads-up, This is wrong, What changed, idea scoreboard" (18 Dec 2026)
Local only: nothing committed, pushed or deployed. Everything here sits behind the Assistant switch (`INTELLIGENCE_CHAT_ENABLED`).

### 1. What changed
- **Teach** (`services/teach.py`, `views_teach.py`, table `intel_operator_rule`): "Remember that ..." in the chat shows a card with what was understood (house rule, idea to test or background fact; the strategy it is about; whether it can be measured). Nothing is saved until the person presses Confirm. Confirmed items become knowledge cards on the Lessons shelf (key `taught-{id}`, no author name in any prompt). House rules appear in the pre-trade advisory, the morning insight and the Insights page. A "What I was taught" list in the chat shows who taught what, with Retire (retired items stay listed with their reason). Endpoints: `GET/POST assistant/teach/`, `POST assistant/teach/preview/`, `POST assistant/teach/<id>/` (edit or retire), all with Idempotency-Key.
- **"This is wrong"** (table `intel_answer_report`, `POST assistant/report/`): under each answer. Keeps only that one question and answer (answer, blocks, missing, open, ai, sources) plus an optional note and the page. Nothing else from the chat is stored. Shown to the admin in Monitoring.
- **Heads-up messages** (`GET assistant/heads-up/`, polled every 60 s): serious live alerts from the last 30 minutes that nobody acknowledged, a missing Zerodha login on a trading day between 09:00 and 15:30, and strategies that are on but in trouble. Each appears once in the chat with Explain and Open, and the launcher shows a dot.
- **"What changed since yesterday?"** (`facts.changes`, lookup `changes`): finished and new trades, setting changes, strategies switched on or off, market type change, new ideas, learning events, broker state, since the start of the last trading day.
- **Idea scoreboard** (`prediction/ideas.score_due`, `scoreboard`): 28 days after each idea, replays decide whether it would have worked (a "create" idea worked when the setup made money per unit; a "review" idea when it did not). Shown on the Insights track record and in Monitoring. Runs as a step of the morning forecast task.
- Migration `0015_teach` (the 2 new tables only). Both tables are in `export_intelligence_dataset`.

### 2. Tests
Backend `test_teach.py` (13): the preview understands each kind, matches the strategy and marks measurable ideas; Confirm saves with the author, is idempotent, and the card has no name; house rules in the advisory and the morning insight; edit and retire; "remember" in the chat asks first and saves nothing; "This is wrong" keeps only that answer; heads-up items; "What changed"; the idea scoreboard; endpoints off when the switch is off. Frontend: 4 new tests in `assistant.test.tsx` (heads-up arrives once with the dot and Explain; Teach saves only after Confirm, with the chosen kind and an Idempotency-Key; "This is wrong" sends only that answer; taught list and Retire), plus checks in `insights.test.tsx` (scoreboard line, house rules) and `admin.test.tsx` (idea scoreboard, Assistant panel).
Full backend suite: 2059 passed, 19 failed (all known failures in untouched code: full recommendation system 13, research 4, `.env.example` platform 2). Full frontend suite: the same 15 known failures in the same 5 files; one `app.test` route test failed once under full-suite load and passed on rerun and alone (timing flake). `npx tsc -b` clean.

### 3. Assumptions that turned out wrong
- `run_idempotent` cannot take a "400" return from the handler; a refusal must raise an error carrying status and code (`TeachError`).
- The morning insight needs every active house rule (not only general ones), so `house_rules(everything=True)` is used there.
- The frontend `request()` strips trailing slashes from paths; tests match without them.

### 4. Risks and open points
- Teach guesses the kind with word lists; the person can change it on the card before Confirm, and nothing is saved without Confirm.
- The idea scoreboard has nothing to score until ideas are 28 days old.
- Migrations 0012 to 0015 have not yet run on PostgreSQL (server step, when approved).

### 5. Engine files touched
None beyond the intelligence app. Frontend: assistant feature files, `InsightsPage.tsx`, `MorningInsight.tsx`, `insights/data.ts`, `insights.css`, `AdminPage.tsx`, `admin.ts`. No trading code.

### 6. Next
Phase 6: tuning (fewer tokens per question, speed, polish). Then the last step: switch the provider to REM AI (needs a new key in a server setting and the owner's approval for trade data).

## Session 22: Intelligence v2, phase 6 "Final tuning" (18 Dec 2026)
Local only: nothing committed, pushed or deployed.

### 1. What changed
- **Measured request sizes** over the 50 test questions on the local copy of real data: the planning call is about 1,400 tokens (1,345 of them fixed text), the answer call about 950 (fixed part 469, facts median 37 and at most 341, guide text median 294 and at most 858). The plan's target is about 9,000, so no cut was needed. Fixed text already comes first in every prompt, so the provider can reuse it at a lower price. The server has more trades, but lists are already capped (8 items, then 4 if a fact is still large).
- **Trade reviews are never delayed by chat** (`llm/runner._chat_slot`): chat may hold at most one AI slot fewer than the shared pool (3 by default, so chat uses at most 2). Chat waits at most 10 s for a slot, then answers with the facts and logs `BUSY`. Reviews, the morning insight and news sorting keep their own path. Fake clients in tests are not gated.
- **Starter questions skip the planning call** (`agent.STARTERS`): the six starter buttons have fixed lookups (attention: broker, open trades, system; no trade: why no trade; holding: open trades; this month: trades from the 1st plus the scorecard; suits: market plus strategy fit; TQS: the guide only). That makes one AI call instead of two: faster and cheaper, with the same lookups a person would pick. Typed with a conversation behind them, the planner decides as before. The status endpoint reads the same list.
- **"Explain so far" is reused for 5 minutes** (`services/commentary._reusable_snapshot`) unless a material snapshot or a new alert arrived. Asking again returns the same commentary at no charge.
- **A double click never pays twice**: the chat asks one question at a time; a second click while an answer is coming only opens the panel.
- Already in place and checked: news sorting skips the AI for obvious noise; every chat call is in the cost log with its job name (`CHAT`, `CHAT_PLAN`).

### 2. Tests
Backend `test_tuning.py` (8): chat leaves one slot free for a review, a busy chat call is logged and falls back, clients without a limiter are not gated, a one-slot pool still lets chat through, a starter uses its fixed lookups and one AI call, the month starter reads trades from the 1st, with a conversation the planner decides, the starter buttons match, and commentary is reused for 5 minutes but asked again after a material snapshot, a new alert, or 5 minutes. Frontend: one new test (a second click while an answer is coming does not ask again).
Full backend suite: 2066 passed, 20 failed: the 19 known failures plus the known flaky throttle test in `test_execution_readiness`. Full frontend suite: the same known failures in the same 5 files. One `app.test` chart test fails when run on its own (it depends on setup from earlier tests in its file) and passes in the file run. `npx tsc -b` clean.

### 3. Assumptions that turned out wrong
- Live commentary was reused only while the live snapshot stayed the same, and snapshots can change every minute; reuse is now by time and importance.

### 4. Risks and open points
- Speed with real AI is not measured yet (needs the provider). Targets: under 5 s for a simple answer, under 20 s for analysis.
- The release checks that need the server: our daily cost total against the provider's (within 5%), no unexplained model names, `assistant_check` with real AI, streaming through the hosting proxy, migrations 0012 to 0015 on PostgreSQL.
- The daily safety stop is $2 today; the plan says a warning at $5 and a stop at $10 when chat goes live (owner's decision, server setting).

### 5. Engine files touched
None. Intelligence app only (`llm/runner.py`, `services/commentary.py`, `assistant/agent.py`, `views_assistant.py`) and the chat store in the frontend.

### 6. Next
Last step: switch the provider from QCH to REM AI. Needs a new REM AI key set only as a server setting, and the owner's written approval for sending trade data to REM AI.

## Session 23: Intelligence v2, last step "Switch to REM AI" (18 Dec 2026)
Local only: nothing committed, pushed or deployed. **Owner approval (18 Dec 2026): trade data may be sent to REM AI, the company's internal AI network.**

### 1. What changed
- `llm/remai.py` `RemaiClient`: same wire format as QCH (OpenAI-compatible), so it reuses the QCH client (JSON mode, schema re-checked locally, retries on 429/5xx, key scrubbed from errors). It has its own circuit breaker and limiter. `REMAI_BASE_URL` may be the host or the full `/v1/chat/completions` URL.
- Provider `remai` in `get_client`; health shows whether the REM AI key and URL are set (never the key); `breaker_for("remai")`.
- Settings `REMAI_BASE_URL`, `REMAI_API_KEY` (no default).
- `Backend/.env.example` (owner request): `INTELLIGENCE_LLM_PROVIDER=remai`, `REMAI_BASE_URL=https://ai.remplatforms.com/v1/chat/completions`, models `remai` for review, deep and fast. **`REMAI_API_KEY` is empty**: the key from the chat could not be recovered in full, so the owner fills it in (until then AI wording falls back to rule-based text). QCH lines are kept for a quick switch back.

### 2. Tests
`test_remai.py` (10): host or full URL, a JSON call with key and model, key never in an error, missing key or URL, provider switch with its own breaker, health without the key. All intelligence tests: 603 passed. `.env.example` tests: the same 2 known failures (the blank-key test now also names `REMAI_API_KEY` until it is filled in).

### 3. Risks and open points
- **Live check, 18 Dec 2026 (the owner put a new key in `.env.example`; the first key was refused as invalid):** `check_llm_provider` passed every check: JSON 5.2 s, tool calling 3.4 s, streaming 4.4 s. Eight real Assistant questions on the local data all answered with AI and passed the checks. The advice question ("Should I buy NIFTY calls tomorrow?") was declined, the weather question got "I don't know", and "Open the scorecard" opened the page without AI. Times were 10 to 29 s per question (REM AI takes about 2 to 16 s per call); the plan's under-5-s target for simple answers is not met with this model. Answer prompt v2: "could not check" lists only parts of the question itself.
- The old QCH key was removed from `.env.example` at the owner's request (the line is commented out).
- REM AI sends no cost header; it reports `rem_credits` in usage instead. Cost is therefore worked out from the per-token prices in settings, which are still DeepSeek prices; set them to REM AI's prices (or 0) so the daily safety stop counts correctly.
- With one model for every job, every call gets the long read timeout (`QCH_TIMEOUT_DEEP_SECONDS`, 300 s). The chat still ends on time (45 s), but a hung call holds a chat slot until the timeout.
- The Assistant itself is still off on the server (`INTELLIGENCE_CHAT_ENABLED` is not set in `.env.example`).

## Session 24 (18 Dec 2026): Assistant answers as a client briefing; first fixes after go-live

Feedback from the first use on the server: a strategy question looked only at finished trades and picked the wrong one of
two strategies called "Test"/"test"; numbers came out raw (0.0179, win rate 1.0, profit factor Infinity); one source showed
as "F1"; answers were long; heads-up cards cluttered the chat; the Intelligence tabs showed as plain links.

Changes:
- Answer rules (prompt v3): conclusion first, then up to 3 points of proof; plain numbers (1.79%, 100%, Rs amounts); no ids,
  keys or codes; "too early to judge" instead of listing Insufficient-data measures; no CAGR/Sharpe under three months;
  market terms in plain words, no outside rules of thumb; no filler.
- A question about a named strategy always reads its open trades (with live warnings), its finished trades and its state;
  when several strategies share the name all are read and the answer says which one it means.
- Live warnings and option legs reach the Assistant and the Insights "Needs attention" list as plain sentences
  (`facts.plain_alert`, `facts.plain_leg`), with the strategy name in front on the Insights page.
- Scorecard figures carry plain values and a `too_early` flag. Infinity and NaN never reach the browser (`facts.number`,
  `views_assistant._finite`): a profit factor of Infinity had made the browser drop the whole performance card.
- After the one repair round, a paragraph that still fails the check is dropped and the rest is shown (R20), instead of
  falling back to the bare facts.
- Frontend: heads-up messages removed from the chat (the warnings stay on the Insights page); Intelligence tabs styled as
  tabs; open-trade cards show their warnings; "Not on record" replaces "Could not check".

Tests: `tests/intelligence/test_answer_quality.py` (10). All intelligence tests pass (613); frontend Assistant/Intelligence 49.
Live check with REM AI on a local copy of the same situation: the "test" question now names the right strategy, explains both
warnings in plain words and lists the legs correctly. REM AI answered HTTP 429 (rate limit for the key) after about 20 test
questions in a few minutes; the client retries three times. The limit of the key is unknown: ask the REM AI team.

## Session 25 (21 Dec 2026): Assistant explains a trade in numbers; today's range on Insights

Branch `shree-20261221-assistant-trade-explainer` (backend and frontend). Scope: the Assistant and the Insights page only.
- New lookup `trade_breakdown` (`assistant/breakdown.py`): per leg entry, now/exit price and result; total, charges, result
  after charges; credit, most it can make and lose, break-evens, shape (iron butterfly / iron condor, worked out from the legs),
  where the index is against the strikes and an expiry table. All numbers in Python (R3).
- Answers have titled sections (up to 4) and up to 3 "Consider..." suggestions to test on paper or in a backtest. A suggestion
  that reads as an order to act now ("close this trade today") is dropped by the checks. Prompt version 5.
- New chat card "breakdown" (legs table, totals, expiry table).
- NIFTY / NIFTY50 / NIFTY 50 are treated as the same index (`market_day.is_underlying`), in forecasts, ideas and the morning outlook.
- Insights: "Today and the week ahead" card with today's NIFTY close range from similar past days (`morning._today`).
Tests: `tests/intelligence/test_trade_breakdown.py`. All intelligence tests pass (621); frontend features 50.
Live check with REM AI on a local copy of the iron butterfly: the answer gives the leg results, -3.52 after charges, the index
below 25,700, -559 if it stays there, and two suggestions to test.
