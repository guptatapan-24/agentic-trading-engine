# Intelligence layer: runbook

The layer is advisory only. It reads what the engine stores, writes its own `intel_*` tables, and talks to Gemini. It never
places, changes or cancels an order, never enables or activates a strategy, and its failure never affects trading or the
execution-readiness checks. Everything below is safe to do while the engine is trading.

## 1. Is it healthy?

* `GET /api/v1/intelligence/health/` (staff): enabled flag, provider, whether a model and key are configured, today's spend
  against the budget (`operations.budget.alarm`), circuit-breaker state, reviews waiting, failures in the last 24 h.
* `GET /api/v1/intelligence/metrics/`: Prometheus text. Use a staff session, or set `INTELLIGENCE_METRICS_TOKEN` and scrape
  with `Authorization: Bearer <token>`. Useful gauges: `intelligence_reviews_pending`, `intelligence_llm_failures_24h{status}`,
  `intelligence_llm_cost_usd_today`, `intelligence_budget_alarm`, `intelligence_circuit_breaker_open`, `intelligence_lessons{status}`,
  `intelligence_suggestion_reject_rate` (-1 = no decisions yet), `intelligence_calibration_brier{strategy}`, `intelligence_high_alerts`.
* The `celery-intelligence` Supervisor program consumes queue `intelligence` only. If it is down, nothing breaks: episodes are
  rebuilt by the 30-second sweep once it is back, and reviews are generated then. It is deliberately NOT a readiness role.
* Alarms worth wiring: `intelligence_budget_alarm == 1`, `intelligence_circuit_breaker_open == 1` for more than 10 minutes,
  `intelligence_reviews_pending` growing for a day, a rising `intelligence_llm_failures_24h`.

## 2. Turn it off (and on)

| Goal | Setting | Effect |
|---|---|---|
| Stop everything | `INTELLIGENCE_ENABLED=false` | The Fill hook, sweeps, live monitor, advisory and capture become no-ops. Tables and data stay. |
| Keep episodes, stop the model | `INTELLIGENCE_REVIEWS_ENABLED=false` | Episodes, live monitoring, rule-based findings and reports continue; no tokens are spent. |
| Use no key | leave `GEMINI_API_KEY` empty | Reviews fall back to rule-based output. |

Restart the web and `celery-intelligence` processes after changing settings. Beat entries are only registered when the layer is enabled.

## 3. Re-run things

* One trade's review: `POST /api/v1/intelligence/episodes/<id>/review/rerun/` (Idempotency-Key required). If a real review
  already exists for the same evidence, prompt and model it returns `UNCHANGED`; a fallback review is replaced.
* Rebuild episodes after a bug fix or a metrics version bump: `python manage.py backfill_episodes --dry-run`, then without `--dry-run`
  (idempotent; `--force` recomputes unchanged ones).
* A strategy's aggregated review: `POST /api/v1/intelligence/strategies/<KEY>/weekly-review/`.
* Statistics and lessons are recomputed from stored evidence on every closed trade; there is nothing to repair by hand.

## 4. Rotate or improve prompts

A new prompt never replaces the active one automatically. The code defines the next version as an inactive candidate; then:

```
python manage.py run_intelligence_evals --prompt-version 4 --model <model>            # score only
python manage.py run_intelligence_evals --prompt-version 4 --model <model> --activate # activate only if it wins
```

The golden set (`apps/intelligence/evals/golden/*.json`) is scored on schema validity, grounding, invented numbers, parameter
validity, agreement with the rule analyzers and advice discipline. A candidate must not regress any hard metric
(schema validity, fatal rate, invented-number rate) and must have a strictly better composite. Scores are stored on the template.
Real runs cost tokens (about 5 calls per template). Add golden cases by dropping a JSON file in that folder.

To go back: set `active=true` on the older `intel_prompt_template` row and `false` on the newer (Django shell). Old reviews keep the
prompt version that produced them.

## 5. Spend control

* `INTELLIGENCE_DAILY_BUDGET_USD` (0 = unlimited) is enforced before every call using the day's logged cost; prices come from
  `INTELLIGENCE_PRICE_INPUT_PER_MTOK_USD` / `..._OUTPUT_...`. **With prices left at 0 the guard counts nothing.**
* The alarm writes one `intelligence.budget.alarm` AuditEvent per day when spend passes `INTELLIGENCE_BUDGET_ALARM_PCT` (80).
* Over budget, reviews degrade to rule-based fallbacks; the next run after the budget resets replaces them with real ones.
* Per-call caps: `INTELLIGENCE_MAX_INPUT_TOKENS`, `INTELLIGENCE_MAX_OUTPUT_TOKENS` (thinking tokens bill as output).

## 6. Back up, and the cleanup flag

`CLEANUP_DATABASE_ON_START=true` wipes the whole database on every container start. The layer protects its data:

* On start, if any `intel_*` row exists the reset is **skipped** with a warning and the engine starts normally.
* `python manage.py flush` is refused while intelligence data exists (override: `--i-understand-intelligence-data-loss`).
* Back up before anything destructive: `python manage.py export_intelligence_dataset --out /backups/intel-$(date +%F)`
  (add `--include-evidence` for frozen evidence packs and raw LLM logs). The export is JSONL plus a manifest with SHA-256 per file.
* A flush also deletes staff users and sessions; recreate a staff user with `python manage.py createsuperuser`.
* To really start from scratch, export first, then flush with the override flag.

## 7. Gemini: network and data handling

* The container must reach `generativelanguage.googleapis.com` over HTTPS (egress). A blocked network shows up as LLM status `ERROR`/`TIMEOUT`,
  an open circuit breaker, and fallback reviews; trading is unaffected.
* **What is sent:** a whitelisted, sanitised evidence pack for one trade (parameters, indicator values, metrics, fills, sizing, risk checks, flags),
  or aggregated statistics for a weekly review. **Never sent:** broker account ids, contract ids, gateway/session ids, tokens, raw broker events,
  engine idempotency keys, execution ids, the API key. Strategy and instrument names and the operator's `intent_note` are sent as quoted data after
  sanitising (control characters, code fences and our data markers removed, length-capped).
* Trade data is financial information about your account activity. Check Google's current terms for the Gemini API on your plan (paid-tier
  and free-tier data-use terms can differ, in particular whether submitted content may be used to improve Google's products; verify this on Google's
  site, I have not confirmed it here). Do not send real trading data with a key whose terms you have not read. Decide this before enabling reviews on LIVE accounts.
* Rotate the key by changing `GEMINI_API_KEY` in the deployment environment and restarting `celery-intelligence`. A key that was ever pasted into
  chat, a ticket or a commit should be treated as leaked.

## 7b. QCH gateway (DeepSeek): network, data handling, switching

* **Path:** the layer calls `QCH_BASE_URL` (a company LiteLLM proxy). Verified on 2026-10-23: the proxy forwards to `api.deepseek.com`, DeepSeek's
  public hosted API. Anything in a prompt therefore leaves the company network and is processed by DeepSeek. What is sent is the same whitelist as in
  section 7. **Do not enable it on LIVE or real PAPER trading data until the company has approved this data flow in writing** (CLAUDE.md R8 amendment).
* **Switch on:** set `QCH_API_KEY` (secret, deployment environment only), `INTELLIGENCE_LLM_PROVIDER=qch`, `INTELLIGENCE_MODEL_REVIEW=deepseek-v4-flash`,
  optional `INTELLIGENCE_MODEL_DEEP=deepseek-v4-pro`, `INTELLIGENCE_LLM_TIMEOUT_SECONDS=120`; restart `celery-intelligence` and the web workers.
  Verify: `python manage.py check_llm_provider` (synthetic prompts, writes nothing, prints no key). **Switch off / back to Gemini:** change
  `INTELLIGENCE_LLM_PROVIDER`; nothing else depends on it. Model ids are env-only.
* **Reachability:** the host or container must reach the gateway URL over HTTPS (VPN/allow-list may be needed). An unreachable gateway shows up as LLM
  status `ERROR`/`TIMEOUT`, an open circuit breaker (`GET health/`), and fallback reviews; trading is unaffected (R2).
* **Cost:** each call's exact cost comes from the gateway header and is stored in `intel_llm_run_log.cost_usd`; failed or cut-off calls are accounted too.
  Measured on 5 synthetic golden reviews (2026-10-23): flash about $0.006 and 26 s per review, pro about $0.03 and 96 s (up to 214 s). Thinking tokens
  are billed inside the completion; `QCH_THINKING=disabled` turns thinking off (cheaper and faster, not yet evaluated for review quality).
* **Limits:** the gateway owner stated there is no rate limit. We still cap concurrent calls (`INTELLIGENCE_LLM_MAX_CONCURRENCY`, shared through Redis;
  falls back to per-process if Redis is down) and honour 429/`Retry-After` if one ever appears. `json_schema` strict mode is refused by the gateway, so
  every answer is validated locally; an answer cut off by the token limit is retried once with double the budget (`QCH_MAX_TOKENS_CEILING`).
* **Rotate the key:** change `QCH_API_KEY` and restart. The key shown in a chat or ticket must be treated as leaked.

## 7c. Operator journal and downloadable reports (Phase 8)

* **What is recorded:** the create / change / enable request (whitelisted fields only; no secrets), every operator note (append-only), every new strategy
  version with its exact parameter / risk-profile / timeframe diff, strategy actions (enable, pause, flatten), manual orders, suggestion decisions, review
  feedback and advisory acknowledgements. Table `intel_operator_event`; the actor is `UNKNOWN` when the engine endpoint had no identity. It is not a click logger.
* **Sweep:** `sweep_operator_events` runs every 60 s in `celery-intelligence`. If events seem missing, check the worker, then the `intel_cursor` rows named
  `journal_*`. Re-running is safe: every engine row has one idempotency key.
* **Reports:** `GET /api/v1/intelligence/episodes/<id>/report/?format=json|markdown|html|pdf`. A closed trade's report is stored once (`intel_report_artifact`, with its
  SHA-256 shown in the PDF footer); a changed report (for example after a suggestion decision) becomes a new row and the old one is never edited. An open trade gives a
  live view that is not stored. `INTELLIGENCE_REPORT_PDF_ENABLED=false` answers 501 `REPORT_PDF_DISABLED`; a missing `reportlab` answers 501
  `REPORT_PDF_UNAVAILABLE`; the other formats keep working.
* **Access:** on `Ai-backend` the intelligence API is open to anyone who can reach the server (no login). Reports contain P&L and parameters: restrict access at the
  network level or restore the staff check before exposing the app.
* **Backups:** both new tables are in `export_intelligence_dataset` and are covered by the flush guard.

## 7d. Session records and the daily Intelligence Report (Phase 9)

* **Switch:** `INTELLIGENCE_SESSION_RECORD_ENABLED=true` (needs `INTELLIGENCE_ENABLED=true` and a restarted `celery-intelligence` + beat). Nothing is built while it is off; the read API still gives a live view.
* **What runs:** `build_session_records` every 5 minutes refreshes today's and yesterday's record for each exchange that has strategies (NSE for INR instruments, NYSE otherwise) and freezes a record
  `INTELLIGENCE_SESSION_FINALIZE_MINUTES` (default 30) after the close. A FINAL record never changes. The optional model summary is produced at freezing time, only if `INTELLIGENCE_REVIEWS_ENABLED=true`
  and a model is configured; otherwise the report says why there is none. It costs about $0.002 and 10 s per session on `deepseek-v4-flash`.
* **Reports:** `GET /api/v1/intelligence/reports/daily/?date=YYYY-MM-DD&zone=XNSE|XNYS&format=json|markdown|html|pdf`. `date` is the exchange-local session date (each exchange's own current date when omitted). The
  report is stored (`intel_report_artifact`, kind DAILY) only when every included exchange's record is FINAL; otherwise the header says "live view" and nothing is stored. The Sessions tab in the UI offers the same.
* **Rebuilding a day:** a FINAL record is intentionally immutable. To see the current numbers of a past day use the live API (`sessions/<zone>/<date>/` for a day with no stored record, or the report endpoint). Deleting a
  FINAL row is a database operation outside this layer and should be treated like deleting any audit record.
* **Missing days:** a day with no stored record (the layer was off) is rendered as a live view from stored rows; its "decisions not taken" depend on the engine ledger still holding those rows (newest 500 per strategy).
* **Hours:** regular hours are fixed in `services/session.py` (NSE 09:15-15:30 IST, NYSE 09:30-16:00 ET). Holidays and early closes are not modelled; on a holiday the record simply shows no activity.
* **Backups:** `intel_session_record` is in `export_intelligence_dataset` and the flush guard.

## 7e. Outside context: calendars, news, announcements (Phase 10)

* **Switch on:** set `FINNHUB_API_KEY` and `MARKETAUX_API_KEY` in the deployment environment (never in a committed file), `INTELLIGENCE_CONTEXT_ENABLED=true`, optionally `INTELLIGENCE_CONTEXT_SOURCES` (default `finnhub,marketaux,rbi,fed`), restart `celery-intelligence` and beat. **Switch it on early: context cannot be back-filled**, so a trade entered before collection began will say "no outside context had been collected".
* **Where requests happen:** only in the `poll_context` beat task inside `celery-intelligence` (every 5 minutes; each job is due-gated by its own interval). Web requests, reports, briefs, metrics and the API only read stored rows. The container needs HTTPS egress to `finnhub.io`, `api.marketaux.com`, `rbi.org.in` and `www.federalreserve.gov`.
* **Budget:** Finnhub Pro about 5 to 7 requests per cycle (shared with the engine's own Finnhub use). Marketaux is on a FREE plan (100 requests a day): the poller makes about 24, stops at `MARKETAUX_DAILY_CALL_CAP` (60) and when the provider reports 5 requests left. Upgrade the plan before raising the cap.
* **Health:** `GET /api/v1/intelligence/health/` shows each source as OK / FAILING / NOT_CONFIGURED / NO_DATA_YET / DISABLED. A failing source backs off (the wait doubles per failure up to 6 hours) and recovers by itself; a missing key is NOT_CONFIGURED, not an error. The session report's source line shows the same.
* **Data terms:** headlines and calendar entries are stored and shown in internal reports with their source and publication time. Check each vendor's licence for redistribution before sharing a report outside the company (Finnhub and Marketaux terms, RBI and Federal Reserve press releases are public documents). Marketaux's free plan returns short descriptions only.
* **Retention:** items older than `INTELLIGENCE_CONTEXT_RETENTION_DAYS` (120) are deleted nightly unless a frozen trade links to them. Tables `intel_context_*`, `intel_episode_context` and `intel_daily_brief` are in the dataset export and the flush guard.
* **Not covered:** India company news and sentiment (Finnhub returns nothing for NSE symbols; verified), NSE corporate events, IBKR news (needs gateway work and news subscriptions), outside-context scoring by a model.
* **Daily brief:** `GET /api/v1/intelligence/briefs/<XNSE|XNYS>/<YYYY-MM-DD>/` (stored, or a live view). It is rebuilt every 15 minutes until the exchange opens and then frozen.

## 7f. Learning upgrades and the playbook (Phase 11)

* **Daily task:** `daily_learning` (every 24 h in `celery-intelligence`) now also resolves experiments, refreshes the edge monitor, performance slices and calibration, then writes the digest. A failing step is logged and the others still run.
* **Reading the Learning tab:** *Lessons* show the chance it is luck (q): a lesson is promoted only if q <= 0.10 after correcting for how many lessons are being tested. *Experiments* are measurement plans, never instructions: acknowledge the ones you will keep an eye on, reject the ones that do not apply (a reason is required). *Edge monitor* flags a strategy whose recent trades drift away from its own early trades: it needs 15 closed trades, and about 1 stable strategy in 20 still raises a false alarm within 50 trades. *Performance* shows a pooled mean next to the raw one for slices with few trades.
* **Thresholds** (env `INTELLIGENCE_LEARNING_THRESHOLDS`, JSON): `fdr_q` (0.10), `experiment_min_n` (8), `experiment_days` (90), `cusum_ref_n` (10), `cusum_k` (0.75), `cusum_h` (10), `cusum_clip` (3), `cusum_min_calibration` (15). Do not lower `cusum_h` without re-running the simulation in the Session 12 notes: the textbook values false-alarm far too often with a short baseline.
* **Switching off:** nothing here has its own switch: it runs with the learning loop (`INTELLIGENCE_ENABLED`). Plans are created from rule findings, so they appear even when the language-model review is switched off.
* **Metrics version 3:** the first sweep after deployment recomputes every closed episode once (new `operator.*` and `selection.risk_profile` keys); frozen evidence packs and reviews are untouched.

## 7g. Trading agents (separate app)

* `apps/agents` reads this layer's tables and acts on PAPER through engine endpoints. The layer itself still never
  places, changes or cancels an order. Runbook: `docs/agents/RUNBOOK.md`.
* Agent model calls appear in `intel_llm_run_log` with scope `AGENT` and count against today's spend here. If the
  intelligence budget alarm fires, check agent spend first (`AGENTS_DAILY_BUDGET_USD`).
* Agents may acknowledge live alerts; those show `acknowledged_by = agent:<name>`.
* Switching the layer off (`INTELLIGENCE_ENABLED=false`) leaves agents with no fresh data; they keep running rules on
  engine state but most situations stop appearing.

## 8. Known limits (by design)

* One trade is not evidence. Reviews, suggestions and lessons carry `n`; lessons stay hypotheses until confirmed on later trades.
  With about one options entry per expiry this takes a long time. That is correct behaviour.
* Option live IV is only known at strategy evaluations; option MAE/MFE is only as good as the live snapshots.
* Counterfactuals are hypotheses: option filters can only be tightened, the stock replay ignores sizing, risk and real commissions, and every
  extra comparison raises the chance of a lucky result (the response states the number of comparisons).
* Delayed paper data makes bar-based path metrics approximate; episodes carry `PAPER_DELAYED_DATA` and learn at half weight.
