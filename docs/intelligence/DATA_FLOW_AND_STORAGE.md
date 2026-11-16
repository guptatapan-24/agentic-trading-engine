# Intelligence layer: data flow, storage and daily PDF report (design, read-only analysis)

Written 2026-10-23 from the code in `Backend/trading-engine` (branch `feature/intelligence-layer`). Linked from CLAUDE.md section 8b.
Legend: **VERIFIED** = read in code (file given). **PROPOSED** = not built. **UNVERIFIED** = could not be confirmed from the repo; must be checked before it is relied on.
Nothing in this file changes code, schema or configuration.

## 1. How the intelligence layer relates to Flink, Kafka, PostgreSQL/TimescaleDB and Django

### 1.1 The trading data path that exists today (VERIFIED)

```
IBKR gateway service (gateway/IB_gateway/.../broker_worker.py)         publishes market.raw.v1
Django outbox (apps/market_data/fallback.py -> OutboxEvent)            publishes market.raw.v1 (fallback providers) and others
        |  Kafka (apache/kafka 3.9, docker-compose.options.yml)
        v
Flink job "market-pipeline-v1" (streaming/flink/jobs/market_pipeline.py, Flink 1.20.1, PyFlink UDFs)
  5 stages linked only by Kafka topics:
  market_normalization -> bar_aggregation -> indicator_computation ; stale_price_detection ; stream_health
  topics: market.raw.v1 -> market.canonical.v1 -> market.bars.v1 / market.indicators.v1 / market.quality.v1
        |
        v
Django command consume_market_streams (apps/market_streams/management/commands/consume_market_streams.py)
  group finflock-backend-market-persistence-v2, manual offset commit AFTER PostgreSQL commit
  persist_bar / persist_indicator / persist_quality (apps/market_streams/services.py) -> MarketBar, IndicatorValue (+ quality)
        |
        v
coordinate_bar_readiness -> StrategyEvaluationJob -> Celery queue strategy_evaluation -> plugin evaluate()
  -> StrategySignal/Target -> rebalancing -> sizing -> risk -> OMS -> execution -> BrokerCommand -> Fill
  apply_execution updates positions/attribution
```

Other Kafka topics (required list, `EXECUTION_REQUIRED_KAFKA_TOPICS`, settings.py:343): `strategy.inputs.v1, strategy.targets.v1, portfolio.rebalance.planned.v1, risk.decisions.v1, orders.events.v1, executions.events.v1, reconciliation.events.v1, system.health.v1, dead-letter.v1`. They are fed from the `OutboxEvent` table by the outbox publisher (`apps/event_bus/services.py publish_batch`, task `publish_outbox_events`). `ConsumedEvent`, `DeadLetterEvent`, `ReplayRequest`, `StreamHealthMetric` give idempotent consumption, dead-lettering and replay.

### 1.2 Where the intelligence layer touches that path (VERIFIED)

| Component | Relationship | Evidence |
|---|---|---|
| Kafka | **None at runtime.** The layer produces and consumes no Kafka topic and writes no `OutboxEvent` (rule R2). The only mention is a boolean `kafka_enabled` copied into `RunConfigSnapshot.data_source_flags`. | `grep kafka apps/intelligence` -> capture.py:36 only |
| Flink | **No runtime link.** One offline import: `counterfactuals.py` calls `streaming.flink.jobs.processing.compute_indicator` so a replay uses the engine's own indicator definitions (Cutler RSI etc.). | counterfactuals.py:132 |
| Flink/Kafka outputs | Read **from PostgreSQL after the consumer persisted them**: `MarketBar` (versioned bars) and `IndicatorValue`, plus `InstrumentMarketState`. | services/metrics.py `_latest_bars`, services/live.py |
| Trade events | `post_save(Fill)` in `IntelligenceConfig.ready()` -> `transaction.on_commit` -> Celery `process_fill` on queue `intelligence` (Redis), plus a 30 s `sweep_fills` beat with a cursor (`IntelCursor`). **Celery/Redis, not Kafka.** | apps.py, tasks.py |
| Django | Staff-only read API under `/api/v1/intelligence/`, additive hooks in `apps/strategies/views.py` (advisory field, intent note), settings, beat, supervisor program `celery-intelligence`. | urls.py, PROGRESS.md |
| PostgreSQL | All `intel_*` tables live in the **default** database (`DATABASES["default"]` from `DATABASE_URL`, settings.py:69; no `DATABASE_ROUTERS` set). | settings.py |
| TimescaleDB | **Not used by the core engine database.** The compose file runs plain `postgres:16-alpine`. Timescale appears only in (a) the separate nightly NFO ingestion (`TIMESCALE_DB_URL`, see `ingestionclaude.md`) and (b) the **remote market-data database** read through `REMOTE_FEATURE_DB_URL` (`apps/market_data/remote_features.py`) for RPS features. Intelligence has no connection to either. | compose, ingestionclaude.md, remote_features.py |

### 1.3 Implemented vs missing

Implemented and verified: episode building from attributed fills, deterministic metrics, evidence snapshots, LLM review (Gemini client, grounding), suggestions with R1 safety, live monitor from persisted state (no new gateway calls), run-config capture, learning loop, advisory, weekly review, counterfactuals, evals, metrics endpoint, markdown report.

Missing (all PROPOSED in CLAUDE.md 8b): QCH/DeepSeek client (the Gemini client is the only real provider), capture of wizard selections and `risk_profile` (the layer never references it today: `grep risk_profile apps/intelligence` is empty), operator journal, session record, external context, chat, PDF/HTML export.

Facts that constrain the proposals:
* **No intraday option path is stored anywhere.** Live option P&L only exists from `EpisodeLiveSnapshot` rows created from now on.
* **`index_event_risk_feature` in the remote DB is documented as empty** (`remote_features.py` docstring) and `rps.py:319-355` hard-codes `event_risk=0.0`, `event_risk_data_available=False`. There is therefore no existing event-risk feed to reuse; Phase 10 must bring its own.
* **Where an event arrives at the engine vs at intelligence:** the Flink/Kafka market path runs without any intelligence code. If Flink or Kafka is down, intelligence still works on whatever was persisted; it just has no new bars. That asymmetry is by design (R2).

## 2. Will all intelligence data live in our existing database?

Yes, PROPOSED to stay that way: one default PostgreSQL, tables prefixed `intel_`, soft references into engine tables (R12), no new datastore. Redis stays only a broker/limiter (not a source of truth).

### 2.1 Already persisted (VERIFIED, `apps/intelligence/models.py`, migrations 0001-0006)
`intel_prompt_template`, `intel_llm_run_log` (every LLM call incl. raw and parsed response, tokens, cost), `intel_cursor`, `intel_trade_episode` (+ `_leg`, `intel_episode_metrics`, `intel_episode_evidence_snapshot` immutable), `intel_trade_review` (scopes TRADE/WEEKLY/STRATEGY), `intel_mistake_finding`, `intel_suggestion`, `intel_review_feedback`, `intel_idempotent_request`, `intel_run_config_snapshot` (data-source flags, regime, advisory shown, **one** `intent_note`), `intel_episode_live_snapshot`, `intel_live_alert`, `intel_lesson`, `intel_lesson_evidence`, `intel_performance_stat`, `intel_calibration_stat`, `intel_learning_event`, `intel_suggestion_outcome`, `intel_pre_trade_advisory`.

### 2.2 Not persisted today
| Item | Today | Proposal |
|---|---|---|
| Ticker / exchange / strategy / timeframe / risk profile chosen in the wizard | Only the resolved parameters exist inside `StrategyVersion.configuration_snapshot`; the profile name and band are not recorded by intelligence | `RunConfigSnapshot.selection` JSON (Phase 8) |
| Operator notes / changes / manual orders / decisions | One overwritten `intent_note`; suggestion decisions and review feedback only | `intel_operator_event`, append-only (Phase 8) |
| Daily digest | Computed on request (`services/digest.py`), not stored | stored inside the session record (Phase 9) |
| Session record | Does not exist | `intel_session_record`, `intel_session_event` (Phase 9) |
| News / calendars / daily brief | Does not exist | `intel_context_source/_item`, `intel_episode_context`, `intel_daily_brief` (Phase 10) |
| Chat threads | Does not exist | `intel_chat_thread`, `intel_chat_message` (Phase 12); CopilotKit's own thread persistence is a separate product, so we store them |
| Generated reports | Built on the fly by `report.build_report` and returned; **no stored artifact, no hash** | `intel_report_artifact` (frozen JSON + hash + versions), PDF/HTML re-rendered deterministically (Phase 8/9) |
| Counterfactual sweeps | Computed per request | keep per request; store only the ones cited in a stored report |

### 2.3 Durability risks to keep in the design (VERIFIED)
* `CLEANUP_DATABASE_ON_START=true` (and the committed `.env.example` sets it) flushes every table. Phase 1 added a strict guard (`check_intelligence_flush_guard`, `flush` override) that refuses while any `intel_` row exists. New tables are automatically covered because the guard counts rows in `intel_*` models; **each new phase must add its models to that check and to the dataset export** (`export_intelligence_dataset`).
* `compact_operational_records` only deletes published outbox rows, completed broker snapshots and old stream health (`apps/event_bus/tasks.py`). It does not touch `intel_*`.
* Engine rows that intelligence points at can be deleted by the guarded strategy delete; hence soft FKs plus denormalised identity columns (R12). The same rule applies to every new table.
* A database backup/restore policy for `intel_*` is **UNVERIFIED** (not in the repo); the RUNBOOK should state one before Phase 9.

## 3. Optional PDF export: "Intelligence Report - 23 October 2026"

### 3.1 What exists / does not exist (VERIFIED)
* `GET /api/v1/intelligence/episodes/<id>/report/` returns JSON or Markdown from persisted rows (`services/report.py`, `views_live.py:143`). Per trade only; no daily report; no PDF/HTML.
* `reportlab` 5.0.0, `Jinja2` and `Markdown` are installed in the **global** Python, but **not in the project `.venv` and not in `requirements.txt`**. The PDF library must be added to `requirements.txt` and verified on Python 3.10 and in the Docker image (UNVERIFIED until installed there).

### 3.2 How the daily report would work (PROPOSED, depends on Phase 9 session record)
1. **Source = persisted rows only.** A builder `services/daily_report.py` reads `intel_session_record` for (zone, session_date) plus the closed/open `TradeEpisode`s, `TradeReview`s, `LiveAlert`s, `intel_operator_event`, context items known that day, suggestions and learning events of that day. No call to a broker, Kafka, news API or LLM at export time.
2. **Per zone, never mixed:** the title is `Intelligence Report - 23 October 2026` with one section per market zone (NSE/Asia-Kolkata and NYSE/America-New_York have their own session dates and currencies; money is never summed across currencies, R5).
3. **Sections:** header (generated time, `report_version`, `metrics_version`, `prompt_version`, model, data sources used and which were unavailable) -> headline per currency with n -> timeline -> trades opened/closed with exit reason and flags -> open positions at close -> decisions not taken with gate margins -> alerts and exceptions -> what the operator selected or changed (ticker, strategy, risk profile, timeframe, notes) -> outside context as known that day (each item with source and `published_at`) -> reviews and mistakes -> suggestions/experiments proposed and decisions taken -> learning events -> data-quality flags -> narrative (labelled model-generated, cites keys, only present if a validated narrative exists).
4. **"Unavailable" is printed, never filled.** A section without data prints `No data recorded` or `Source unavailable: <reason>`. If the LLM was down the narrative section is omitted and the report says so. This is the R15 rule in report form.
5. **Frozen then rendered:** generate the structured report JSON from the ledger once at session close (beat task in the intelligence worker, idempotent per zone+date+evidence hash), store it in `intel_report_artifact` with a SHA-256, then render PDF/HTML/Markdown from the stored JSON on demand. Rendering is deterministic (reportlab `invariant=1`), so the same stored report always yields the same file. A late correction creates a new artifact version; it never edits the old one (R21).
6. **API (staff-only, Idempotency-Key not needed for GET):** `GET /api/v1/intelligence/reports/daily/?date=2026-10-23&zone=XNSE&format=pdf|html|md|json`; `POST .../reports/daily/regenerate/` (throttled, idempotent). `Content-Disposition: attachment; filename="finflock_intelligence_report_XNSE_2026-10-23.pdf"`. Frontend: "Download" menu on the Session page and the report page.
7. **Optional:** off by default `INTELLIGENCE_REPORT_PDF_ENABLED`; when the library is absent the endpoint returns 501 with a clear code and JSON/Markdown still work.
8. **No interference:** rendering runs in the web process only on a staff request, bounded by a size cap and timeout; the pre-generation runs in `celery-intelligence`; neither touches engine tables except by read.

### 3.3 Verification gates for this feature
* Golden fixtures: AAPL trade day, NIFTY condor skipped on RPS 58 vs 60, idle day, two zones the same day, a day with the LLM down, a day with the context source down.
* PDF test: text extraction contains every selection and number in the stored JSON; hash of two renders is identical.
* Live gate (R15): generate the report for a real PAPER day and compare three numbers by hand with the broker statement.

### 3.4 PDF layout (PROPOSED; A4 portrait, reportlab, one section per market zone)

This is **not** the engine's Decision ledger export (that exists: per-strategy CSV from the grid toolbar, last 500 bars). The PDF is the cross-strategy, frozen, narrative report.

| Page | Block | Content (all from stored rows; empty -> "No data recorded") |
|---|---|---|
| Header on every page | Title bar | `Intelligence Report - 23 October 2026` / `NSE - Asia/Kolkata - session 09:15-15:30 IST - INR`; footer: page n/N, report hash (first 12 chars), versions |
| 1 | Source status strip | Engine DB, market data (flag `PAPER_DELAYED_DATA` if delayed), LLM provider/model, news/calendar sources: each OK / UNAVAILABLE with reason |
| 1 | Headline tiles | Closed trades (n), net P&L after costs (this currency only), open positions, decisions evaluated / entered / no-trade / errors, HIGH alerts, operator actions. A note appears when n < 8: "too few trades to conclude" |
| 1 | The day in brief | Model narrative (max ~6 lines), labelled `Model-generated, every figure checked against stored data`, or "Narrative unavailable: <reason>" |
| 2 | Timeline | table: time (market zone) / strategy / event (signal, risk, order, fill, alert, operator action, context) / detail / ref key |
| 3 | Trades | one card per episode: instrument, strategy, **risk profile and what it set**, timeframe, entry/exit times, gross / costs / net, exit reason, flags, MAE/MFE (or "approximate" / "unavailable" for options), review verdict and process grade, mistakes with severity |
| 4 | Decisions not taken | from the engine strategy ledger rows frozen at close: strategy / bar time / decision / score vs threshold / margin / reason |
| 4 | Open at close | position, mark, % of max loss/profit, distance to strikes or exits, DTE, quote freshness |
| 5 | Your inputs today | selections made (ticker, exchange, strategy, timeframe, risk profile, lots), parameter changes with diffs, notes, manual orders, suggestion decisions, with time |
| 6 | Outside context (as known that day) | calendar events (central bank, earnings, macro), news items: source / published time / tag / relevance; split "known at entry" vs "arrived during hold"; context metrics (`ctx.*`) with n |
| 7 | Learning and next time | lessons created / promoted / retired with n and interval; suggestions and experiments proposed (HYPOTHESIS labelled, metric to watch, min n); outcomes resolved; calibration shifts |
| 8 | Exceptions and data quality | resizes, errors, kill switches, reconciliation breaks, flags, failed sources |
| Appendix | Provenance | key index for every `[ref]`, metrics/prompt/report versions, model, generation time, SHA-256 of the stored JSON |

Charts (reportlab graphics, only when >= 2 real points exist, otherwise a one-line "not enough data"): cumulative closed P&L by time; open-position P&L from `EpisodeLiveSnapshot`.
Per-trade PDF (Phase 8) is pages 3 plus the trade's timeline, inputs, context and playbook, with the same header, footer and hash.

## 4. Open questions that block parts of the plan
1. Which database does production use, and is TimescaleDB expected for `intel_*` (nothing requires it; hypertables are not needed at current volumes)? UNVERIFIED.
2. Backup/restore policy for the default database. UNVERIFIED.
3. Rate limit, context window and data-handling terms of the QCH gateway (tests show it forwards to `api.deepseek.com`).
4. Whether IBKR news subscriptions exist, and which India event sources are licensed for use.
5. Exact "report day" convention: session date per exchange zone (proposed) vs operator-local calendar day.
