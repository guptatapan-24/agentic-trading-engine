import {useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {ApiError, mutationOptions, request} from '../../api/client'
import {DataTable, DetailDrawer, EmptyState, ErrorState, PageHeader, Skeleton, StatusBadge, TerminalPanel, formatDateTime, formatNumber} from '../../components/ui'
import {IntelligenceTabs} from './IntelligenceTabs'
import {intelligenceQueries} from './queries'
import type {CalibrationRow, IntelligenceLesson, LearningEventRow, PerformanceRow} from './types'

const VIEWS = ['Feed', 'Lessons', 'Performance', 'Calibration', 'Weekly', 'What-if'] as const
type View = typeof VIEWS[number]

const STATUS_TONE: Record<string, 'positive' | 'info' | 'warning' | 'critical' | 'neutral'> = {
  ESTABLISHED: 'positive', SUPPORTED: 'info', HYPOTHESIS: 'warning', REFUTED: 'critical', RETIRED: 'neutral',
}

export function describePredicate(predicate: IntelligenceLesson['predicate']) {
  const [mode, conditions] = Object.entries(predicate)[0] ?? ['all', []]
  const text = conditions.map((c) => `${c.metric} ${c.op} ${Array.isArray(c.value) ? `[${c.value.join(', ')}]` : String(c.value)}`)
  return text.join(mode === 'any' ? ' OR ' : ' AND ')
}

export function describeEvent(event: LearningEventRow): string {
  const p = event.payload as Record<string, unknown>
  const statement = String(p.statement ?? '')
  switch (event.type) {
    case 'LESSON_CREATED': return `New hypothesis to test: ${statement}`
    case 'LESSON_REINFORCED': return `A trade supported: ${statement} (n = ${String(p.n)}, now ${String(p.status)})`
    case 'LESSON_CONTRADICTED': return `A trade contradicted: ${statement} (n = ${String(p.n)}, now ${String(p.status)})`
    case 'LESSON_PROMOTED': return `Promoted to ${String(p.to)}: ${statement} (n = ${String(p.n)}, posterior ${String(p.posterior)})`
    case 'LESSON_RETIRED': return `${String(p.to ?? 'Retired')}: ${statement}`
    case 'STAT_SHIFT': return `Performance moved from ${String(p.from_bps)} to ${String(p.to_bps)} bps (n = ${String(p.n)}). ${String(p.note ?? '')}`
    case 'CALIBRATION_SHIFT': return `Probability calibration off in bin ${String(p.bin)}: predicted ${String(p.predicted)}, observed ${String(p.observed)} (n = ${String(p.n)})`
    case 'SUGGESTION_RESOLVED': return `Applied suggestion on ${String(p.parameter)} judged ${String(p.result)} (n before ${String(p.n_before)}, after ${String(p.n_after)})`
    default: return event.type
  }
}

const interval = (low: number | null, high: number | null) => (low === null || high === null ? 'no interval (n < 2)' : `${formatNumber(low, 1)} to ${formatNumber(high, 1)}`)

export function LearningPage() {
  const [view, setView] = useState<View>('Feed')
  const [currency, setCurrency] = useState('')
  const [lessonId, setLessonId] = useState<number | null>(null)
  const [strategyKey, setStrategyKey] = useState('')
  const queryClient = useQueryClient()
  const weekly = useQuery({...intelligenceQueries.weeklyReviews(), enabled: view === 'Weekly'})
  const sweep = useQuery({...intelligenceQueries.optionsSweep(strategyKey.trim().toUpperCase()), enabled: view === 'What-if' && Boolean(strategyKey.trim())})
  const requestWeekly = useMutation({
    mutationFn: () => request<{status: string}>(`intelligence/strategies/${strategyKey.trim().toUpperCase()}/weekly-review/`, mutationOptions('POST', {}, true)),
    onSuccess: () => queryClient.invalidateQueries({queryKey: ['intelligence', 'weekly']}),
  })
  const digest = useQuery(intelligenceQueries.digest(7))
  const feed = useQuery({...intelligenceQueries.learningFeed(), enabled: view === 'Feed'})
  const lessons = useQuery({...intelligenceQueries.lessons(), enabled: view === 'Lessons'})
  const lesson = useQuery(intelligenceQueries.lesson(lessonId))
  const performance = useQuery({...intelligenceQueries.performance(currency), enabled: view === 'Performance'})
  const calibration = useQuery({...intelligenceQueries.calibration(), enabled: view === 'Calibration'})
  const denied = [digest.error, feed.error, lessons.error].some((e) => e instanceof ApiError && (e.status === 401 || e.status === 403))

  const lessonColumns = [
    {id: 'statement', header: 'Lesson', cell: (l: IntelligenceLesson) => <div className="primary-cell"><strong>{l.statement}</strong><span className="mono">{describePredicate(l.predicate)}</span></div>},
    {id: 'strategy', header: 'Strategy', cell: (l: IntelligenceLesson) => l.strategy_key},
    {id: 'status', header: 'Status', cell: (l: IntelligenceLesson) => <StatusBadge status={l.status} tone={STATUS_TONE[l.status]} />},
    {id: 'n', header: 'Trades', align: 'right' as const, className: 'mono', cell: (l: IntelligenceLesson) => `n = ${l.n} (${l.supporting_trades} for, ${l.contradicting_trades} against)`},
    {id: 'forward', header: 'Later trades', align: 'right' as const, className: 'mono', cell: (l: IntelligenceLesson) => l.forward_trades},
    {id: 'effect', header: 'Effect (bps)', align: 'right' as const, className: 'mono', cell: (l: IntelligenceLesson) => l.effect_size_bps === null ? '—' : `${formatNumber(l.effect_size_bps, 1)} (${interval(l.effect_ci_low, l.effect_ci_high)})`},
  ]
  const performanceColumns = [
    {id: 'who', header: 'Slice', cell: (r: PerformanceRow) => <div className="primary-cell"><strong>{[r.strategy_key, r.strategy_version ? `v${r.strategy_version}` : '', r.instrument].filter(Boolean).join(' · ') || 'All'}</strong><span>{[r.mode, r.regime, r.structure].filter(Boolean).join(' · ')}</span></div>},
    {id: 'currency', header: 'Currency', cell: (r: PerformanceRow) => r.currency},
    {id: 'n', header: 'n', align: 'right' as const, className: 'mono', cell: (r: PerformanceRow) => `${r.n} (${r.wins} winning)`},
    {id: 'mean', header: 'Mean return (bps)', align: 'right' as const, className: 'mono', cell: (r: PerformanceRow) => r.mean_return_bps === null ? '—' : formatNumber(r.mean_return_bps, 1)},
    {id: 'ci', header: '95% interval', align: 'right' as const, className: 'mono', cell: (r: PerformanceRow) => interval(r.ci_low_bps, r.ci_high_bps)},
    {id: 'net', header: 'Net P&L', align: 'right' as const, className: 'mono', cell: (r: PerformanceRow) => `${formatNumber(r.sum_net_pnl, 2)} ${r.currency}`},
  ]
  const calibrationColumns = [
    {id: 'strategy', header: 'Strategy', cell: (r: CalibrationRow) => r.strategy_key || 'All strategies'},
    {id: 'bin', header: 'Predicted probability', cell: (r: CalibrationRow) => r.bin === 'ALL' ? 'All (Brier score)' : r.bin},
    {id: 'n', header: 'n', align: 'right' as const, className: 'mono', cell: (r: CalibrationRow) => r.n},
    {id: 'pred', header: 'Predicted', align: 'right' as const, className: 'mono', cell: (r: CalibrationRow) => r.predicted_mean === null ? '—' : r.predicted_mean.toFixed(2)},
    {id: 'obs', header: 'Observed', align: 'right' as const, className: 'mono', cell: (r: CalibrationRow) => r.observed_rate === null ? '—' : r.observed_rate.toFixed(2)},
    {id: 'brier', header: 'Brier', align: 'right' as const, className: 'mono', cell: (r: CalibrationRow) => r.brier === null ? '' : r.brier.toFixed(3)},
  ]
  const currencies = [...new Set((performance.data ?? []).map((r) => r.currency))].sort()

  return <>
    <PageHeader eyebrow="Intelligence" title="What the system has learned" description="Lessons and statistics kept in the database from your closed trades. Nothing is trained: a lesson is a tested statement, and it stays a hypothesis until it holds up over many trades." />
    <IntelligenceTabs />
    {denied && <ErrorState title="Staff sign-in required" error={new Error('The intelligence API is staff-only.')} />}
    {digest.data && <TerminalPanel id="intelligence-learning-digest" title={`Last ${digest.data.window_days} days`}>
      <dl className="detail-list">
        <div><dt>Closed trades</dt><dd>{digest.data.closed_trades.total}{Object.entries(digest.data.closed_trades.per_currency).map(([code, e]) => ` · ${code}: n = ${e.n}, ${e.wins} winning`).join('')}</dd></div>
        <div><dt>Lessons</dt><dd>{Object.entries(digest.data.lessons.by_status).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(', ')}</dd></div>
        <div><dt>Suggestions waiting for you</dt><dd>{digest.data.open_suggestions}</dd></div>
      </dl>
      {digest.data.notes.map((note) => <p key={note}><small>{note}</small></p>)}
    </TerminalPanel>}
    <div className="tabs" role="tablist" aria-label="Learning views">{VIEWS.map((name) => <button key={name} role="tab" aria-selected={view === name} className={view === name ? 'active' : ''} onClick={() => setView(name)}>{name}</button>)}</div>
    {view === 'Feed' && (feed.isLoading ? <Skeleton lines={5} /> : <TerminalPanel id="intelligence-learning-feed" title="After every trade, what changed">
      {feed.isError ? <ErrorState error={feed.error} compact /> : (feed.data ?? []).length === 0
        ? <EmptyState title="Nothing learned yet" description="After each closed trade this lists new hypotheses, lessons that were supported or contradicted, and shifts in the statistics." />
        : <ul>{[...(feed.data ?? [])].reverse().map((event) => <li key={event.id}><small>{formatDateTime(event.created_at)}</small> {describeEvent(event)}</li>)}</ul>}
    </TerminalPanel>)}
    {view === 'Lessons' && (lessons.isLoading ? <Skeleton lines={5} /> : <TerminalPanel id="intelligence-learning-lessons" title="Lessons">
      {lessons.isError ? <ErrorState error={lessons.error} compact /> : <DataTable rows={lessons.data ?? []} columns={lessonColumns} getRowKey={(l) => l.id} selectedRowKey={lessonId} onRowSelect={(l) => setLessonId(l.id)} caption="Lessons" emptyTitle="No lessons yet" emptyDescription="Lessons appear when a review proposes a testable pattern. They stay hypotheses for a long time, which is correct." />}
    </TerminalPanel>)}
    {view === 'Performance' && (performance.isLoading ? <Skeleton lines={5} /> : <TerminalPanel id="intelligence-learning-performance" title="Performance by slice (per currency, never summed across currencies)" actions={<select aria-label="Currency filter" value={currency} onChange={(event) => setCurrency(event.target.value)}><option value="">All currencies</option>{currencies.map((code) => <option key={code} value={code}>{code}</option>)}</select>}>
      {performance.isError ? <ErrorState error={performance.error} compact /> : <DataTable rows={performance.data ?? []} columns={performanceColumns} getRowKey={(r) => `${r.strategy_key}|${r.strategy_version}|${r.instrument}|${r.regime}|${r.structure}|${r.mode}|${r.currency}`} caption="Performance" emptyTitle="No statistics yet" emptyDescription="Statistics appear after the first closed trade." />}
    </TerminalPanel>)}
    {view === 'Calibration' && (calibration.isLoading ? <Skeleton lines={5} /> : <TerminalPanel id="intelligence-learning-calibration" title="Is the model's probability of profit right?">
      {calibration.isError ? <ErrorState error={calibration.error} compact /> : <DataTable rows={calibration.data ?? []} columns={calibrationColumns} getRowKey={(r) => `${r.strategy_key}|${r.bin}`} caption="Calibration" emptyTitle="No calibration data" emptyDescription="Needs closed option trades with a recorded probability of profit." />}
      <small>Calibration needs many trades. Small bins are shown for transparency and never raise an alarm.</small>
    </TerminalPanel>)}
    {view === 'Weekly' && <TerminalPanel id="intelligence-learning-weekly" title="Aggregated strategy reviews (hypotheses with test plans, never instructions)" actions={<div className="row-actions">
      <input aria-label="Strategy key" placeholder="STRATEGY_KEY" value={strategyKey} onChange={(event) => setStrategyKey(event.target.value)} />
      <button className="button-secondary" disabled={!strategyKey.trim() || requestWeekly.isPending} onClick={() => requestWeekly.mutate()}>{requestWeekly.isPending ? 'Queuing…' : 'Review now'}</button>
    </div>}>
      {requestWeekly.isSuccess && <small>Queued. It appears here when the model has answered.</small>}
      {weekly.isLoading ? <Skeleton lines={4} /> : weekly.isError ? <ErrorState error={weekly.error} compact /> : (weekly.data ?? []).length === 0
        ? <EmptyState title="No weekly reviews yet" description="They run once a week per strategy, and say 'insufficient data' until there are enough closed trades." />
        : (weekly.data ?? []).map((row) => <article key={row.id} className="panel"><header className="row-actions"><strong>{row.strategy_key}</strong><StatusBadge status={row.is_fallback ? 'RULE-BASED' : row.verdict} tone={row.is_fallback ? 'warning' : 'neutral'} /><small>n = {row.sample_n} · {formatDateTime(row.created_at)}</small></header><p>{row.summary}</p></article>)}
    </TerminalPanel>}
    {view === 'What-if' && <TerminalPanel id="intelligence-learning-whatif" title="What if the entry gates had been tighter? (option trades, hypotheses only)" actions={<input aria-label="Strategy key" placeholder="STRATEGY_KEY" value={strategyKey} onChange={(event) => setStrategyKey(event.target.value)} />}>
      {!strategyKey.trim() ? <EmptyState title="Enter a strategy key" description="For example RPS_OPTIONS_AUTO_SELECTOR." /> : sweep.isLoading ? <Skeleton lines={4} /> : sweep.isError ? <ErrorState error={sweep.error} compact /> : sweep.data && <>
        <ul>{sweep.data.warnings.map((w) => <li key={w}><small>{w}</small></li>)}</ul>
        <DataTable rows={sweep.data.results} getRowKey={(r) => `${r.filter}|${r.threshold}`} caption="Filter sweep" emptyTitle="Nothing to show" emptyDescription={`n = ${sweep.data.n_trades} option trades.`} columns={[
          {id: 'f', header: 'Filter', cell: (r) => `${r.filter.replaceAll('_', ' ')} ${String(r.threshold)}`},
          {id: 'k', header: 'Kept / removed', align: 'right' as const, className: 'mono', cell: (r) => `${r.n_kept} / ${r.n_removed}${r.too_few ? ' (too few)' : ''}`},
          {id: 'm', header: 'Mean kept (bps)', align: 'right' as const, className: 'mono', cell: (r) => r.mean_kept_bps === null ? '—' : formatNumber(r.mean_kept_bps, 1)},
          {id: 'd', header: 'Difference (bps)', align: 'right' as const, className: 'mono', cell: (r) => r.delta_bps === null ? '—' : formatNumber(r.delta_bps, 1)},
          {id: 'c', header: 'Holds after correction', cell: (r) => r.holds_after_correction ? 'yes' : 'no'},
        ]} />
        <small>{sweep.data.comparisons} filter settings were compared; the more that are tried, the likelier one looks good by luck.</small>
      </>}
    </TerminalPanel>}
    <DetailDrawer open={lessonId !== null} title="Lesson" subtitle={lesson.data?.statement} onClose={() => setLessonId(null)}>
      {lesson.isLoading && <Skeleton lines={4} />}
      {lesson.isError && <ErrorState error={lesson.error} compact />}
      {lesson.data && <>
        <dl className="detail-list">
          <div><dt>Status</dt><dd><StatusBadge status={lesson.data.status} tone={STATUS_TONE[lesson.data.status]} /></dd></div>
          <div><dt>Pattern</dt><dd className="mono">{describePredicate(lesson.data.predicate)}</dd></div>
          <div><dt>Expected</dt><dd>{lesson.data.expected_effect.outcome_metric.replace('outcome.', '')} {lesson.data.expected_effect.direction}</dd></div>
          <div><dt>Evidence</dt><dd>n = {lesson.data.n}; confidence {lesson.data.posterior_mean.toFixed(2)}</dd></div>
        </dl>
        {lesson.data.note && <p><small>{lesson.data.note}</small></p>}
        <DataTable rows={lesson.data.evidence ?? []} getRowKey={(e) => e.episode_id} caption="Evidence" emptyTitle="No evidence yet" columns={[
          {id: 'ep', header: 'Trade', cell: (e) => `#${e.episode_id}${e.origin ? ' (proposed it)' : ''}`},
          {id: 'v', header: 'Verdict', cell: (e) => e.origin ? 'does not count' : e.verdict.toLowerCase()},
          {id: 'o', header: 'Outcome (bps)', align: 'right' as const, className: 'mono', cell: (e) => e.outcome_value === null ? '—' : formatNumber(e.outcome_value, 1)},
          {id: 'w', header: 'Weight', align: 'right' as const, className: 'mono', cell: (e) => e.weight},
          {id: 'f', header: 'Later trade', cell: (e) => e.forward ? 'yes' : 'no'},
        ]} />
      </>}
    </DetailDrawer>
  </>
}
