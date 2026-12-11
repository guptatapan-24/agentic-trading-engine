# Readability redesign: shared contracts

This is a companion to `REDESIGN_PLAN.md`. These shapes are the agreement between the backend story/news work, the backend LLM/report work and the frontend. Change them only here, and tell every stream.

All money values are plain numbers, with a `currency` field next to them. They are never summed across currencies (R5). Times are ISO-8601 UTC strings; the frontend shows them in IST.

## 1. Trade story (`apps/intelligence/services/story.py`)

`build_story(episode, *, now=None) -> dict`

- Deterministic, with no LLM and no network.
- Works for OPEN episodes (from live snapshots) and for closed ones (from the frozen evidence plus snapshots).
- Never raises: on error it returns `{"version": "S1", "available": False, "reason": "..."}`.

```json
{
  "version": "S1",
  "available": true,
  "as_of": "2026-12-11T07:59:00+00:00",
  "is_open": true,
  "currency": "INR",
  "outcome": {
    "net_pnl": 2156.74, "basis": "MARK",
    "pct_of_max_profit": 87.1, "pct_of_max_loss": null,
    "best_pnl": 16866.24, "best_at": "...", "worst_pnl": -2188.51, "worst_at": "...",
    "giveback_pct": 87.2, "days_to_expiry": 4
  },
  "structure": {"strategy": "IRON_CONDOR", "planned_legs": 4, "filled_legs": 3,
                 "missing_roles": ["SHORT_PUT"], "complete": false},
  "decision": {
    "quality": "WEAK",
    "against_model": true,
    "gates": [
      {"key": "rps", "name": "Entry score (RPS)", "plain": "Is option premium rich and is price likely to stay in range?",
       "value": 46.53, "threshold": 35.0, "margin": 11.53, "passed": true, "enforced": true},
      {"key": "tqs", "name": "Trade quality (TQS)", "plain": "...", "value": 20.98, "threshold": 28.0,
       "margin": -7.02, "passed": false, "enforced": false}
    ],
    "band": "NO_TRADE", "size_multiplier": 0.0, "pop": 0.22, "net_ev": -192.90
  },
  "reasons": [
    {"code": "TIME_DECAY", "direction": "helped", "impact": 1900.12, "currency": "INR",
     "confidence": "approx", "plain": "Time decay added about ₹1,900.12.",
     "numbers": {"impact": 1900.12}, "evidence_refs": ["story.attr.time"]}
  ],
  "attribution": {"price": -1200.0, "time": 1900.12, "volatility": 800.0, "costs": -95.51,
                   "slippage": -310.0, "other": 162.13, "method": "BS_BACKSOLVED_IV",
                   "snapshots_used": 2179, "approximate": true},
  "news": ["<news impact item, §2>"],
  "verdict": {"code": "LUCKY_WIN", "so_far": true, "plain": "Lucky win so far"},
  "headline_template": "In profit so far mainly from time decay, but ...",
  "next_time_template": ["Skip setups the model marks NO TRADE."]
}
```

### Fields

- **Reason codes** (closed set):
  - `ENTERED_AGAINST_MODEL`
  - `INCOMPLETE_STRUCTURE`
  - `PRICE_NEAR_SHORT_STRIKE`
  - `PRICE_BREACHED_SHORT_STRIKE`
  - `TIME_DECAY`
  - `PRICE_MOVE`
  - `VOLATILITY_CHANGE`
  - `SLIPPAGE`
  - `COSTS`
  - `GAVE_BACK_PROFIT`
  - `EXIT_TIMING`
  - `NEWS_WINDOW_IMPACT`
  - `EVENT_DURING_TRADE`
  - `QUOTES_STALE`
- **`direction`:** `helped` | `hurt` | `neutral` | `data`.
- **`confidence`:** `high` | `approx` | `low`.
- **`reasons` sorting:** by `abs(impact)` descending; reasons with no ₹ value come after, in the code order above.
- **`verdict.code`:** `GOOD_TRADE` | `LUCKY_WIN` | `UNLUCKY_LOSS` | `BAD_TRADE` | `NOT_ENOUGH_INFO`.
  - Decision quality is `GOOD` when no gate failed, the model did not say NO_TRADE and the structure is complete.
  - It is `WEAK` when any of those is false.
  - It is `UNKNOWN` when there is not enough data.
- **`plain`:** every `plain` string is built from a template with the numbers formatted in it. It is the AI-free fallback text.

### Flat fact keys
`flatten(story)` produces `story.*` keys (for example `story.reasons.0.impact` and `story.attribution.time`). Grounding and citations use these keys. The LLM stream adds them to `facts.build_facts`.

### Metrics v5
`services/metrics.py` gains these unitless, DSL-safe keys for closed episodes:

| Key | Type |
|---|---|
| `story.against_model` | bool |
| `story.structure_complete` | bool |
| `story.attr_time_pct_risk` | number |
| `story.attr_price_pct_risk` | number |
| `story.attr_vol_pct_risk` | number |
| `story.giveback_pct` | number |
| `story.min_short_distance_pct` | number |
| `story.news_hit` | bool |
| `ctx.news_topic_in_hold` | text, comma list |

`METRICS_VERSION = "5"`. Frozen snapshots of older episodes are never rewritten.

## 2. News relevance and impact

### `ContextItem` additive fields (migration in `apps/intelligence` only)

| Field | Type | Values |
|---|---|---|
| `relevance` | char, null | `NIFTY_DIRECT` / `INDIA_MARKET` / `SECTOR` / `GLOBAL_RISK` / `NOT_RELEVANT` |
| `topic` | char, null | `RBI` / `INFLATION` / `RATES` / `FII_FLOWS` / `OIL` / `GEOPOLITICS` / `COMPANY` / `IPO` / `OTHER` |
| `expected_effect` | char, null | `UP` / `DOWN` / `VOLATILITY` / `UNCLEAR` |
| `classified_at` | datetime, null | |
| `classifier_model` | char | blank allowed |
| `impact_json` | JSON, default `{}` | the measured reaction (§2 `reaction` + `trades`). **Named `impact_json`, not `impact`**: `ContextItem.impact` already exists (calendar impact low/medium/high, Phase 10). |
| `relevance_source` | char, blank allowed | `AI` / `RULE` / "" (not yet classified) |

Migration: `0011_readability_story_news` (also adds `TradeReview.explain`, JSON default `{}`).

### News impact item
```json
{
  "item_id": 812, "published_at": "2026-12-11T07:55:00+00:00", "source": "rbi",
  "title": "Government Stock - Auction Results: Cut-off", "kind": "ANNOUNCEMENT",
  "relevance": "INDIA_MARKET", "topic": "RATES", "relevance_source": "AI|RULE",
  "reaction": {"window_minutes": 30, "underlying": "NIFTY50", "change_pct": -0.41,
               "expected_abs_pct": 0.12, "abnormal_pct": -0.29, "baseline_n": 20,
               "label": "BIG|SMALL|NONE|UNAVAILABLE", "paper_delayed": false},
  "trades": [{"episode_id": 9, "strategy": "TEST", "pnl_change": -1200.0, "currency": "INR"}],
  "plain": "NIFTY fell 0.41% in the 30 minutes after this; TEST lost ₹1,200.00 in that window."
}
```
Wording rule: "after" / "during", never "caused" or "because of" (R19).

## 3. AI explanation (prompt `trade_review` v4)

The existing v3 output keeps all its fields, and gains an `explain` object, which is stored in the new `TradeReview.explain` JSON field (default `{}`):
```json
{
  "headline": "≤ 25 words",
  "verdict": "GOOD_TRADE|LUCKY_WIN|UNLUCKY_LOSS|BAD_TRADE|NOT_ENOUGH_INFO",
  "why": [{"text": "≤ 25 words", "direction": "helped|hurt|neutral",
           "reason_code": "TIME_DECAY", "evidence_refs": ["story.reasons.0.impact"]}],
  "next_time": ["≤ 20 words"],
  "analyst_note": "2–4 sentences",
  "source": "AI|TEMPLATE"
}
```
- **Grounding additions:**
  - `reason_code` must be in `story.reasons`
  - `direction` must equal that reason's direction
  - no internal keys (`opt.`, `margin.`, `exec.`, `outcome.`, `ctx.`, `story.`) in the text
  - no causal verbs about news
  - numbers must be in the facts (existing check)
- **Fallback:** `source: TEMPLATE`, built from `story.headline_template`, `reasons[:5].plain` and `next_time_template`.

The open-trade explanation (`POST episodes/<id>/live-commentary/`) returns the same `explain` shape, together with its existing fields.

## 4. Report response (`GET episodes/<id>/report/`, `REPORT_VERSION = "3"`)

Each section gains:
```json
{"id": "summary", "title": "Summary", "importance": "primary|secondary|technical", "default_open": true, "blocks": []}
```

The existing block types `kv`, `table`, `text` and `list` stay. New block types:

| type | shape |
|---|---|
| `verdict` | `{verdict, label, headline, so_far, source: "AI"/"TEMPLATE", result: {value, currency, basis}, status, flags: [str], subtitle}` |
| `reasons` | `{title?, items: [{direction, text, impact, currency, confidence, code}]}` |
| `stat_strip` | `{items: [{label, value, unit: "INR"/"%"/"days"/"text"/"number", currency?, tone: "positive"/"negative"/"neutral"/"warning", hint?}]}` |
| `chart_series` | `{unit: "INR", currency, points: [{t, v}], markers: [{t, kind: "entry"/"alert"/"news"/"peak"/"worst"/"exit", label}]}` |
| `news_impact` | `{items: [news impact item §2]}` |
| `gate_checks` | `{items: [gate §1 decision.gates]}` |
| `steps` | `{items: [str]}` (numbered "next time" list) |

Section order: `summary` (verdict, reasons, steps) → `numbers` (stat_strip, chart_series) → `news` (news_impact) → technical, folded: `entry_checks`, `legs`, `timeline`, `context`, `inputs`, `selection`, `metrics`, `provenance`. The existing review sections (mistakes, strengths, suggestions, playbook, learned) are `secondary`.

Daily report (`GET reports/daily/`): the same section and block types. The primary sections are `day_summary` (`text` + `stat_strip`), `went_well` (`reasons`), `went_badly` (`reasons`), `common_thread` (`list`) and `news` (`news_impact`). The existing sections become `technical`.

Episode list (`GET episodes/`): each row gains `verdict` (code or null), `verdict_label` and `headline` (string or null), from the latest review's `explain`. For open trades they come from the template story, computed cheaply or cached.

Live (`GET episodes/<id>/live/`): gains `story_now` = `{headline, reasons[:3]}` from the template story. Alerts already have their own payload.

## 5. Learning plain fields (additive on existing endpoints)

Each lesson row in `GET lessons/`, `GET lessons/<id>/` and the learning feed gains:
```json
{
  "plain_title": "This strategy loses more often on RBI announcement days.",
  "plain_summary": "In 14 matching trades, 10 lost (71%). Likely range 45–88%. Checked against false alarms from testing many ideas at once.",
  "confidence_label": "Early hint|Looks real|Proven|Didn't hold up",
  "proof": {"n": 14, "hits": 10, "rate": 0.714, "interval": [0.45, 0.88], "effect_bps": -42.0,
            "effect_interval_bps": [-80.0, -5.0], "q_value": 0.04, "posterior": 0.86,
            "method": "Beta posterior, permutation test, Benjamini-Hochberg"}
}
```
- Change points gain `plain_title` and `plain_summary`, for example "Results got worse from 3 Dec: average per trade fell from +0.4% to −0.6% of risk (CUSUM alarm)".
- Performance rows gain `plain_summary`.
- Calibration rows gain `plain_summary`, for example "When the model said ~20% chance of profit, 3 of 12 trades (25%) were profitable."
- Weekly reviews gain plain bullets.
- The statistics themselves are unchanged. The AI prompts keep receiving the technical fields; the UI shows `plain_*` first and `proof` numbers beside it.

Label mapping: HYPOTHESIS gives Early hint, SUPPORTED gives Looks real, ESTABLISHED gives Proven, REFUTED or RETIRED gives Didn't hold up.

## 6. Ownership (to avoid edit conflicts)

- **Stream A (story, news, learning):**
  - new: `services/story.py`, `services/plain.py`, `context/relevance.py`
  - edits: `services/metrics.py`, `services/dsl.py`, `services/context_view.py` (new functions only), `context/poller.py`, `views_learning.py`, learning-related serializers
  - all `models.py` changes and the migration
  - tests
- **Stream B (LLM, report):** `services/facts.py`, `prompts.py`, `grounding.py`, `reviews.py`, `commentary.py`, `session_narrative.py`, `session_report.py`, `weekly.py`, `report.py`, `report_export.py`, `views.py`, `views_live.py`, `views_reviews.py`, `views_sessions.py`, `evals/*`, `services/evals.py`, tests.
- **Stream C (frontend):** `Frontend/src/features/intelligence/**` only.
- **Nobody touches:**
  - `.env`, `.env.example`, `config/*` (including `settings.py` and beat)
  - `apps/` outside `apps/intelligence`
  - other frontend features
- **Left alone, because the operator is fixing them separately:**
  - live % of max loss
  - leg-completeness detection in `episodes.py`
  - the alert life cycle in `live.py`
  - the `relevant_news_q` GLOBAL rule
  - the overlapping event windows in `context_view.compute`
