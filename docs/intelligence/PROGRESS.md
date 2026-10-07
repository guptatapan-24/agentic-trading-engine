# Intelligence layer: progress

Branch: `feature/intelligence-layer` (from `Ai-backend` b0e5f1e). Python for all work: **3.10** (see NAME_MAP M3).

| Phase | Status | Notes |
|---|---|---|
| 0 Discovery and name map | **Done, approved by delegation ("you do the best")** | NAME_MAP.md, DESIGN.md, verify script + test |
| 1 Skeleton, LLM client, infra tables | **Done** | see Session 2 |
| 2 Episodes and deterministic metrics | **Done, enable on PAPER only after the human check** | see Session 3 |
| 3 LLM review, mistakes, suggestions | **Done, reviews off by default** | see Session 4 |
| 4 Capture, live monitor, report | Not started | |
| 5 Learning loop | Not started | |
| 6 Advisory, weekly, counterfactuals, evals | Not started | |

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
