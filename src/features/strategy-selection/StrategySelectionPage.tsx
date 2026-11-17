import {useEffect, useMemo, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {ErrorState, Skeleton} from '../../components/ui'
import {useSelection} from '../../stores/useSelection'
import {CandidatesTab} from './CandidatesTab'
import {DecisionDrawer} from './DecisionDrawer'
import {CompareTab, ConfigTab, ReviewTab, ShadowTab} from './OtherTabs'
import {OverviewTab} from './OverviewTab'
import {requestLiveEvaluation, selectionQueries} from './queries'
import {ShadowOnlyNote, StateBadge, inr, num} from './shared'
import type {BoardPayload} from './types'
import './strategySelection.css'

const TABS = ['Overview', 'Candidates', 'Compare', 'Review & handoff', 'Shadow log', 'Configuration'] as const
type Tab = typeof TABS[number]

export function StrategySelectionPage() {
  const selection = useSelection()
  const portfolioId = selection.selectedPortfolioId
  const queryClient = useQueryClient()
  const meta = useQuery(selectionQueries.meta())
  const [pendingRun, setPendingRun] = useState(false)
  const latest = useQuery(selectionQueries.latest(portfolioId, pendingRun))
  const run = latest.data?.run ?? null
  const [stage, setStage] = useState<number | null>(null)
  const [overrides, setOverrides] = useState<Record<string, unknown>>({})
  // ?tab=candidates (or any tab name, case and spaces ignored) opens that tab, so a link can point at it.
  const [tab, setTab] = useState<Tab>(() => {
    const wanted = new URLSearchParams(window.location.search).get('tab')?.toLowerCase().replace(/[^a-z]/g, '')
    return TABS.find((t) => t.toLowerCase().replace(/[^a-z]/g, '') === wanted) ?? 'Overview'
  })
  const [drawer, setDrawer] = useState<string | null>(null)
  const [compare, setCompare] = useState<string[]>([])
  const [reviewId, setReviewId] = useState<string | null>(null)

  useEffect(() => { setPendingRun(Boolean(latest.data?.pending)) }, [latest.data?.pending])
  useEffect(() => { if (run && stage === null) { setStage(run.rollout_stage); setOverrides(run.payload?.config?.overrides ?? {}) } }, [run, stage])

  const effectiveStage = stage ?? run?.rollout_stage ?? meta.data?.rollout_stage_default ?? 1
  const differs = Boolean(run) && (effectiveStage !== run!.rollout_stage || JSON.stringify(overrides) !== JSON.stringify(run!.payload?.config?.overrides ?? {}))
  const reeval = useQuery(selectionQueries.reevaluate(run?.run_id ?? null, effectiveStage, overrides, differs))
  const board: BoardPayload | null = (differs ? reeval.data?.payload : run?.payload) ?? null

  const live = useMutation({
    mutationFn: () => requestLiveEvaluation(portfolioId!, effectiveStage, overrides),
    onSuccess: () => { setPendingRun(true); void queryClient.invalidateQueries({queryKey: ['strategy-selection']}) },
  })

  const presets = meta.data?.gating_presets
  const preset = useMemo(() => {
    if (!presets) return 'custom'
    const pick = (name: 'engine' | 'analyst') => Object.entries(presets[name]).every(([k, v]) => (overrides[k] ?? presets.engine[k]) === v)
    return pick('engine') ? 'engine' : pick('analyst') ? 'analyst' : 'custom'
  }, [presets, overrides])
  const setOverride = (path: string, value: unknown) => setOverrides((current) => {
    const defaults = meta.data?.parameters.find((p) => p.path === path)?.value
    const next = {...current}
    if (JSON.stringify(value) === JSON.stringify(defaults)) delete next[path]; else next[path] = value
    return next
  })
  const applyPreset = (name: string) => {
    if (!presets || name === 'custom') return
    Object.entries(presets[name as 'engine' | 'analyst']).forEach(([k, v]) => setOverride(k, v))
  }
  const toggleCompare = (id: string) => setCompare((c) => c.includes(id) ? c.filter((x) => x !== id) : c.length >= 3 ? c : [...c, id])
  const autoCompare = () => {
    if (!board) return
    const ranked = board.candidates.filter((c) => c.rank).sort((a, b) => (a.rank ?? 9) - (b.rank ?? 9) || a.instance_id - b.instance_id)
    const rejected = board.candidates.filter((c) => c.decision === 'REJECTED' && c.legs.length)
      .sort((a, b) => (b.metrics.net_ev_to_max_loss ?? -9) - (a.metrics.net_ev_to_max_loss ?? -9))
    setCompare([...ranked.slice(0, 2), ...rejected.slice(0, 1)].map((c) => c.candidate_id))
    setTab('Compare')
  }
  const parameterValue = (path: string) => overrides[path] ?? meta.data?.parameters.find((p) => p.path === path)?.value

  if (!portfolioId) return <section className="panel ss-section"><p className="ss-muted">Select a portfolio in the top bar.</p></section>
  const liveError = live.error as Error | null

  return <div className="ss-page">
    <header className="page-header"><div><span>Regime-first trade selection</span><h1>Strategy Selection</h1>
      <p>Classify the market, decide which structures are permitted, size strikes to the holding period and require net value after real costs. Every candidate carries the rule record behind its decision. Shadow only: nothing here places or changes an order.</p></div>
      <div className="page-actions"><span className="ss-muted">{run ? `Evaluated ${new Date(run.completed_at || run.created_at).toLocaleString()} · RUN-${run.run_id} · ${run.trigger}${run.decision_slot ? ` ${run.decision_slot}` : ''}` : 'No run yet'}</span>
        <button className="button-primary" disabled={!meta.data?.enabled || live.isPending || pendingRun} onClick={() => live.mutate()}
          title={meta.data?.enabled ? 'Fetch a fresh option-chain snapshot and evaluate' : 'Disabled: set STRATEGY_SELECTION_ENABLED=true on the backend'}>
          {pendingRun ? 'Evaluating…' : 'Live evaluate'}</button></div></header>

    {meta.data && !meta.data.enabled && <div className="ss-note ss-note-warning">Strategy Selection is disabled on the backend (STRATEGY_SELECTION_ENABLED=false): no scheduled runs and no live evaluation. Stored runs remain viewable.</div>}
    {liveError && <div className="ss-note ss-note-critical">{liveError.message}</div>}
    {run?.status === 'FAILED' && <div className="ss-note ss-note-critical">Latest run failed: {run.error}</div>}

    <section className="panel">
      {board && <div className="ss-strip">
        <span>Underlying <b>{board.market.underlying}</b></span><span>Spot <b>{num(board.market.spot)}</b></span>
        <span>Market as of <b>{String(board.market.as_of).slice(0, 16).replace('T', ' ')}</b></span>
        <span>NLV <b>{inr(board.market.nlv)}</b></span><span>Data <b>{board.market.provenance}</b></span>
        <span>Chain strikes <b>{board.market.chain_strikes}</b></span><span>Rules <b>{board.config.version}</b></span>
      </div>}
      <div className="ss-controls">
        <label className="ss-control"><span>Rollout stage (roadmap phase enforced)</span>
          <div className="ss-segment">{(meta.data?.rollout_stages ?? [0, 1, 2, 3]).map((s) => <button key={s} className={s === effectiveStage ? 'active' : ''} onClick={() => setStage(s)}>Stage {s}</button>)}</div></label>
        <label className="ss-control"><span>Run mode</span>
          <div className="ss-segment"><button className="active">Shadow</button><button disabled title="Shadow only in this release">Paper handoff</button></div></label>
        <label className="ss-control"><span>Gating basis</span>
          <select value={preset} onChange={(e) => applyPreset(e.target.value)}><option value="engine">Engine definitions</option><option value="analyst">Analyst definitions</option><option value="custom" disabled>Custom</option></select></label>
        <label className="ss-control"><span>EV / POP distribution (G8)</span>
          <select value={String(parameterValue('probability.volatility_source'))} onChange={(e) => setOverride('probability.volatility_source', e.target.value)}><option value="realised_vol">Realised vol (hv20)</option><option value="atm_iv">ATM implied vol</option></select></label>
        <label className="ss-control"><span>Breach measure (G1)</span>
          <select value={String(parameterValue('breach_measure'))} onChange={(e) => setOverride('breach_measure', e.target.value)}><option value="itm_expiry">ITM at expiry</option><option value="touch">Touch (path)</option></select></label>
        <div className="ss-pills">
          {board && <span className="ss-badge ss-awaiting">{board.market.provenance} DATA</span>}
          <span className="ss-badge ss-shadow">SHADOW · NO HANDOFF</span>
          {differs && <span className="ss-badge ss-eligible">{reeval.isFetching ? 'RE-EVALUATING…' : 'RE-EVALUATED ON FROZEN INPUTS'}</span>}
          {differs && <button className="button-secondary" onClick={() => { setStage(run!.rollout_stage); setOverrides(run!.payload?.config?.overrides ?? {}) }}>Reset to run settings</button>}
        </div>
      </div>
      <div className="tabs" role="tablist">{TABS.map((t) => <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? 'active' : ''} onClick={() => setTab(t)}>
        {t}{t === 'Candidates' && board ? ` ${board.candidates.length}` : ''}{t === 'Compare' ? ` ${compare.length}` : ''}</button>)}</div>
    </section>

    <ShadowOnlyNote />
    {latest.isLoading && <Skeleton lines={8} height={420} />}
    {latest.error && <ErrorState title="Strategy Selection unavailable" error={latest.error} onRetry={() => void latest.refetch()} />}
    {reeval.error && <div className="ss-note ss-note-critical">Re-evaluation failed: {(reeval.error as Error).message}</div>}
    {!latest.isLoading && !run && tab !== 'Shadow log' && <section className="panel ss-section"><p className="ss-muted">No evaluation for this portfolio yet. {latest.data?.pending ? `Run ${latest.data.pending.run_id} is ${latest.data.pending.status.toLowerCase()}.` : 'Runs are created at 09:45, 11:30 and 13:30 IST, or with Live evaluate.'}</p></section>}

    {board && tab === 'Overview' && <OverviewTab board={board} onOpen={setDrawer} />}
    {board && tab === 'Candidates' && <CandidatesTab board={board} compare={compare} onToggleCompare={toggleCompare} onOpen={setDrawer} />}
    {board && tab === 'Compare' && <CompareTab board={board} ids={compare} onAuto={autoCompare} onClear={() => setCompare([])} />}
    {board && tab === 'Review & handoff' && <ReviewTab board={board} candidateId={reviewId} />}
    {tab === 'Shadow log' && <ShadowTab portfolioId={portfolioId} />}
    {board && tab === 'Configuration' && <ConfigTab board={board} overrides={overrides} onOverride={setOverride} />}
    {board && <DecisionDrawer board={board} candidateId={drawer} onClose={() => setDrawer(null)}
      onCompare={(id) => { toggleCompare(id); setDrawer(null); setTab('Compare') }}
      onReview={(id) => { setReviewId(id); setDrawer(null); setTab('Review & handoff') }} />}
    {board && <p className="ss-muted">Regime <StateBadge state={board.regime.regime} /> · {board.candidates.length} candidates · {board.candidates.filter((c) => c.decision === 'SELECTED').length} selected (shadow).</p>}
  </div>
}
