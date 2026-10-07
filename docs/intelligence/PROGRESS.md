# Intelligence layer: progress

Branch: `feature/intelligence-layer` (from `Ai-backend` b0e5f1e). Python for all work: **3.10** (see NAME_MAP M3).

| Phase | Status | Notes |
|---|---|---|
| 0 Discovery and name map | **Done, approved by delegation ("you do the best")** | NAME_MAP.md, DESIGN.md, verify script + test |
| 1 Skeleton, LLM client, infra tables | **Done** | see Session 2 |
| 2 Episodes and deterministic metrics | Not started | |
| 3 LLM review, mistakes, suggestions | Not started | |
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
