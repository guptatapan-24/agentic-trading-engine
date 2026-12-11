# Intelligence layer: frontend progress

Source of truth for the plan: backend `docs/intelligence/PROGRESS.md` and `CLAUDE.md`.

| Phase | Frontend status |
|---|---|
| 0 Discovery | **Done**: FRONTEND_NOTES.md (docs only, zero source changes) |
| 1 Skeleton | **Done**: `src/features/intelligence/{types,queries}.ts` + 1 test; no screen, no existing file touched |
| 2 Episodes | Not started |
| 3 Reviews and suggestions | **Done**: ReviewPanel in the episode drawer |
| 4 Live monitor and report | **Done**: Live trades page, report page, intent note |
| 5 Learning feed | **Done**: Learning tab (feed, lessons, performance, calibration) |
| 6 Advisory | **Done**: advice banner (wizard, edit panel), Weekly and What-if views |

Engine/app files touched in Phase 0: none. New files: `docs/intelligence/FRONTEND_NOTES.md`, `docs/intelligence/PROGRESS.md`.
Baseline: tsc clean; vitest 80 passed / 12 failed before any change.

## 2026-12-11 · Readability redesign, Stream C (frontend)

Built against `Backend/docs/intelligence/REDESIGN_CONTRACTS.md` §1–§5. Every new field is optional; without it the pages render as before.

- New in `src/features/intelligence/`: `time.ts` (IST: `formatIst` → "8 Dec, 10:21 AM", `todayIst`, `formatIstDay`), `glossary.ts` + `Term.tsx` (MUI tooltip, §8 meanings), `format.ts` (signed ₹ via `formatMoney`, %), `story.tsx` (verdict chip, source label "AI-written · checked" / "Auto-summary", reason list, numbered steps, explain view), `intelligence.css` (all classes `intel-`), `redesign.test.tsx` (28 tests).
- `ReportBlocks.tsx`: renderers for `verdict`, `reasons`, `stat_strip`, `chart_series` (Plotly, IST axis, marker list), `news_impact` ("Shows timing, not proof of cause."), `gate_checks`, `steps`; unknown types are skipped. Sections are ordered primary → secondary → technical; primary is always open, technical folded under a "Technical details" divider; `default_open` wins.
- `EpisodesPage.tsx` ("Trades"): Verdict column with headline; drawer opens with the story (result, verdict, why); the key/value list and legs are folded.
- `ReviewPanel.tsx`: `explain` (headline, verdict, why, next time, analyst note) at the top; findings/suggestions unchanged.
- `LivePage.tsx`: "What's happening now" from `story_now` (top 3 reasons), "Explain so far" button (same live-commentary mutation, shows `explain`), strike-distance bars, active alerts first and cleared ones folded (uses `active` / `status` / `cleared_at` if the backend sends them; otherwise all alerts count as active).
- `SessionsPage.tsx` is now "Today" (route unchanged): date defaults to today in IST (fixes the UTC `toISOString` bug), Day/Week toggle (Week links to Learning → Weekly), primary sections first.
- `LearningPage.tsx`: one-line description per view; lessons as cards (plain title, confidence chip, summary, proof line with n / hits / range / effect / q, technical fold) when `plain_title` exists; plain summaries first with the table folded for edge monitor, performance and calibration; weekly `plain_bullets` (field name assumed); `?view=` selects the view.
- Tabs: Today · Trades · Live · Learning.
- Existing tests: two label assertions updated (`Sessions` → `Today` tab, `Explain these numbers` → `Explain so far`).
- Results: `tsc -b` clean; feature tests 28/28; full suite 196 passed / 15 failed, the same 15 that fail before this change (app, BrokerInstrumentSearch, zerodha, and the two intelligence "Staff sign-in required" tests).
