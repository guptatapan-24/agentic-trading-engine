import {lazy, Suspense, useEffect, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {useSearchParams} from 'react-router-dom'
import {ErrorState, Skeleton} from '../../components/ui'
import {post} from '../scorecard/queries'
import {BenchmarkAdmin, BenchmarksView, GROUPS, GroupCells, GroupHeads, GroupSubHeads, groupWidth, RiskSection, VsIndexSection,
  VsPeersSection} from './Benchmarks'
import type {Group} from './Benchmarks'
import {level, money, num, pct, pp, tone} from './format'
import {benchmarkQueries} from './queries'
import type {Alpha, BenchmarkRow, BenchmarkSync, CapitalTable, Report, Week} from './types'
import '../scorecard/scorecard.css'
import './benchmark.css'

const PlotlyChart = lazy(() => import('../../components/charts/PlotlyChart'))

// ------------------------------------------------------------------------------------------- formatting
// Times in IST. The API sends UTC ("…Z" / "+00:00") for server timestamps and "+05:30" for marks: convert any
// offset to Asia/Kolkata; a string without an offset is already local and is shown as is.
const IST = new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23'})
export function dt(s: string | null | undefined) {
  if (!s) return '—'
  if (!/(Z|[+-]\d{2}:?\d{2})$/.test(s)) return s.slice(0, 16).replace('T', ' ')
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return s.slice(0, 16).replace('T', ' ')
  const p = Object.fromEntries(IST.formatToParts(d).map((x) => [x.type, x.value]))
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`
}
// Since-inception CAGR from a few days is a few days blown up to a year: grey, with the status on hover.
const indicative = (si: {status: string; indicative_only?: boolean} | null | undefined) => Boolean(si && (si.indicative_only ?? si.status !== 'OK'))
// The weekly alpha uses the since-inception beta: grey and starred, with the status on hover, when that beta is not "OK"
const alphaWeak = (w: Week | null | undefined) => Boolean(w?.alpha_status && w.alpha_status !== 'OK')
const alphaTitle = (w: Week | null | undefined) => (alphaWeak(w) ? `Beta status: ${w?.alpha_status}. The weekly alpha rests on it.` : undefined)
function WeekAlpha({w, digits = 2}: {w: Week | null | undefined; digits?: number}) {
  return <td className={`sc-mono ${alphaWeak(w) ? 'sc-grey' : tone(w?.alpha)}`} title={alphaTitle(w)}>{pct(w?.alpha, digits)}{alphaWeak(w) && <sup>*</sup>}</td>
}
const weekLabel = (w: Week) => (w.window && w.window !== 'Week' ? `${w.window}${w.state === 'Week to date' ? ' (week to date)' : ''}` : w.state)

const HELP = {
  weekReturn: 'Complete week: NAV at its last close ÷ NAV at the previous week\'s last close − 1. Week to date: the last 7 calendar days. Before the first trade the value is the capital (time-weighted: added capital is not a return).',
  weekCagr: 'The 7-day return annualised: (1 + r)^(365 / 7) − 1, the analyst\'s CAGR formula. Never a part-week annualised. One week annualised swings hard; read it next to the plain return.',
  nifty: 'NIFTY 50 price index, close to close on the same dates as the strategy.',
  excess: 'Strategy return − NIFTY return over the same window.',
  cagrDiff: 'Strategy CAGR − NIFTY CAGR (the sheet\'s "Strategy CAGR minus NIFTY CAGR").',
  weekAlpha: 'Beta-adjusted: return − [risk-free + β × (NIFTY − risk-free)], β estimated since inception.',
  alpha: 'Jensen\'s alpha from daily returns, annualised ×252, against NIFTY 50 with the scorecard risk-free rate.',
  beta: 'Sensitivity to NIFTY: 1 moves with the index, 0 is market-neutral (typical for option selling).',
}

// ------------------------------------------------------------------------------------------- page
export function BenchmarkPage() {
  const [params, setParams] = useSearchParams()
  const asOf = params.get('as_of') || ''
  const mode = (params.get('mode') || 'PAPER').toUpperCase()
  const open = params.get('instance')
  const view = params.get('view') || 'strategies'
  const set = (k: string, v: string | null) => { const p = new URLSearchParams(params); if (v) p.set(k, v); else p.delete(k); setParams(p, {replace: true}) }
  const queryClient = useQueryClient()
  // After "Fetch NIFTY closes": poll every 4 s until the worker records a newer attempt that has finished (3 min cap).
  const [waiting, setWaiting] = useState<{after: number; since: number} | null>(null)
  const q = useQuery({...benchmarkQueries.summary(asOf, mode), ...(waiting ? {refetchInterval: 4000} : {})})
  const refresh = () => setTimeout(() => void queryClient.invalidateQueries({queryKey: ['scorecard']}), 8000)
  const sync = useMutation({mutationFn: () => post('benchmark/sync/', {}),
    onSuccess: () => { setWaiting({after: q.data?.benchmark?.last_sync?.id ?? 0, since: Date.now()}); void q.refetch() }})
  const lastSync = q.data?.benchmark?.last_sync ?? null
  const fresh = Boolean(waiting && lastSync && lastSync.id > waiting.after)
  const [now, setNow] = useState(Date.now())
  useEffect(() => {
    if (!waiting) return
    if (fresh && lastSync?.status !== 'RUNNING') { setWaiting(null); void queryClient.invalidateQueries({queryKey: ['scorecard']}); return }
    const t = setInterval(() => setNow(Date.now()), 4000)
    return () => clearInterval(t)
  }, [waiting, fresh, lastSync?.status, queryClient])
  const stalled = Boolean(waiting && !fresh && now - waiting.since > 180_000)
  const runAll = useMutation({mutationFn: () => post('run/', asOf ? {as_of: asOf} : {}), onSuccess: refresh})
  const s = q.data
  const b = s?.benchmark

  return <div className="sc-page">
    <header className="panel sc-header">
      <div className="sc-title"><span>Finflock / Trading</span><h1>Weekly CAGR</h1>
        <p>Weekly and since-inception CAGR per strategy against NIFTY 50, with alpha and beta, risk, the passive NIFTY weekly index of the same structure and published peers. From the engine's own fills, marks and capital; nothing simulated.</p></div>
      <div className="sc-controls">
        <label>As of <input type="date" value={asOf || s?.as_of || ''} onChange={(e) => set('as_of', e.target.value)} /></label>
        <div className="sc-segment" role="group" aria-label="Mode">{['PAPER', 'LIVE'].map((m) =>
          <button key={m} className={mode === m ? 'active' : ''} onClick={() => set('mode', m)}>{m}</button>)}</div>
        <button className="button-secondary" disabled={sync.isPending || (Boolean(waiting) && !stalled)} onClick={() => sync.mutate()}>{sync.isPending || (waiting && !stalled) ? 'Fetching…' : 'Fetch NIFTY closes'}</button>
        <button className="button-primary" disabled={runAll.isPending} onClick={() => runAll.mutate()}>{runAll.isPending ? 'Queued…' : 'Recompute all'}</button>
      </div>
      <div className="sc-segment bm-views" role="group" aria-label="View">{([['strategies', 'Strategies'], ['benchmarks', 'Benchmarks and peers'], ['admin', 'Admin']] as const).map(([k, label]) =>
        <button key={k} className={view === k ? 'active' : ''} onClick={() => { const p = new URLSearchParams(params); p.delete('instance'); if (k === 'strategies') p.delete('view'); else p.set('view', k); setParams(p, {replace: true}) }}>{label}</button>)}</div>
      {s && <div className="sc-strip">
        <span>As of <b>{s.as_of ?? 'no scorecard run yet'}</b></span>
        <span>{b?.label} <b>{b?.last_date ? `${level(b.last_close)} · ${b.last_date}` : 'no closes stored'}</b></span>
        <span>Source <b>{b?.source ?? '—'}</b></span>
        <span>Risk-free <b>{Object.entries(s.risk_free).map(([c, v]) => `${c} ${(v * 100).toFixed(2)}%`).join(' · ') || 'not set'}</b></span>
        {s.peer_refresh && <span>Peers refreshed <b className={s.peer_refresh.status === 'OK' ? '' : 'sc-neg'}>{s.peer_refresh.day} · {s.peer_refresh.status}</b></span>}
      </div>}
    </header>
    {runAll.isSuccess && <div className="sc-note">Queued in the scorecard worker; the page refreshes when it finishes (usually under a minute).</div>}
    <SyncNote last={lastSync} waiting={Boolean(waiting) && !stalled} pending={Boolean(waiting) && !fresh} stalled={stalled} />
    {(sync.error || runAll.error) && <div className="sc-note sc-note-red">{((sync.error || runAll.error) as Error).message}</div>}
    {b && b.closes === 0 && <div className="sc-note sc-note-amber">No NIFTY 50 closes stored yet. Press "Fetch NIFTY closes" (a Zerodha or IBKR session must be connected).</div>}
    {q.isLoading && <Skeleton lines={8} height={360} />}
    {q.error && <ErrorState title="Weekly CAGR unavailable" error={q.error} onRetry={() => void q.refetch()} />}
    {s && view === 'strategies' && !open && <Overview rows={s.rows} asOf={asOf} onOpen={(k) => set('instance', k)} />}
    {s && view === 'strategies' && open && <Detail k={open} asOf={asOf || s.as_of || ''} mode={mode} onBack={() => set('instance', null)} />}
    {s && view === 'benchmarks' && <BenchmarksView s={s} />}
    {s && view === 'admin' && <BenchmarkAdmin peers={s.peers ?? []} />}
  </div>
}

// What the last NIFTY fetch did: closes stored, or the broker's reason. Never blank after a press.
function SyncNote({last, waiting, pending, stalled}: {last: BenchmarkSync | null; waiting: boolean; pending: boolean; stalled: boolean}) {
  if (stalled) return <div className="sc-note sc-note-amber">Fetch requested 3 minutes ago and the scorecard worker has not picked it up. Check that the celery-scorecard worker is running.</div>
  if (waiting && pending) return <div className="sc-note">Fetch requested; waiting for the scorecard worker…</div>
  if (!last) return null
  const when = `${dt(last.started_at)} IST · ${last.trigger}`
  if (last.status === 'RUNNING') return <div className="sc-note">Last NIFTY fetch ({when}): asking the broker gateway…</div>
  if (last.status === 'OK') return <div className={`sc-note${last.error ? ' sc-note-amber' : ''}`}>Last NIFTY fetch ({when}): stored {last.stored} close{last.stored === 1 ? '' : 's'}{last.first_date ? ` (${last.first_date} → ${last.last_date})` : ''} from {last.source}.{last.error ? ` ${last.error}` : ''}</div>
  return <div className="sc-note sc-note-red">Last NIFTY fetch ({when}) failed: {last.error || 'no reason given'}</div>
}

function useRecompute(asOf: string) {
  const queryClient = useQueryClient()
  return useMutation({mutationFn: (key: string) => post('run/', {instance: key, ...(asOf ? {as_of: asOf} : {})}),
    onSuccess: () => setTimeout(() => void queryClient.invalidateQueries({queryKey: ['scorecard']}), 8000)})
}

function Overview({rows, asOf, onOpen}: {rows: BenchmarkRow[]; asOf: string; onOpen: (k: string) => void}) {
  const [search, setSearch] = useState('')
  const [show, setShow] = useState<Record<Group, boolean>>({risk: true, index: true, peers: true})
  const hasBlocks = rows.some((r) => r.report?.risk !== undefined)
  const cols = hasBlocks ? show : {risk: false, index: false, peers: false}
  const recompute = useRecompute(asOf)
  const shown = rows.filter((r) => !search || `${r.name} ${r.kind} ${r.instance_key}`.toLowerCase().includes(search.toLowerCase()))
    .sort((a, b) => Number(b.report?.status === 'OK') - Number(a.report?.status === 'OK'))
  return <section className="panel sc-section">
    <div className="sc-row">
      <input aria-label="Search" placeholder="Search strategy" value={search} onChange={(e) => setSearch(e.target.value)} />
      <span className="sc-muted">Click a strategy for week-by-week figures, risk, its passive index and peers, the chart, CAGR by capital and its legs. Hover a header for the formula.</span>
      {hasBlocks && <span className="sc-segment" role="group" aria-label="Columns">{(Object.keys(GROUPS) as Group[]).map((g) =>
        <button key={g} className={show[g] ? 'active' : ''} onClick={() => setShow({...show, [g]: !show[g]})}>{GROUPS[g]}</button>)}</span>}
    </div>
    {recompute.isSuccess && <div className="sc-note">Recompute queued for {recompute.variables}.</div>}
    {recompute.error && <div className="sc-note sc-note-red">{(recompute.error as Error).message}</div>}
    {!shown.length ? <p className="sc-muted">No strategies match.</p> :
      <div className="sc-scroll"><table className="sc-table bm-table"><thead>
        <tr><th rowSpan={2}>Strategy</th><th rowSpan={2}>Capital</th>
          <th colSpan={9} className="bm-group">Latest week</th><th colSpan={5} className="bm-group">Since inception</th><GroupHeads show={cols} /><th rowSpan={2} /></tr>
        <tr><th>Week</th><th>P&L</th><th title={HELP.weekReturn}>Return</th><th title={HELP.weekCagr}>Weekly CAGR</th>
          <th title={HELP.nifty}>NIFTY</th><th title={HELP.nifty}>NIFTY CAGR</th><th title={HELP.excess}>Excess</th>
          <th title={HELP.cagrDiff}>CAGR diff</th><th title={HELP.weekAlpha}>Alpha (wk)</th>
          <th>CAGR</th><th>NIFTY CAGR</th><th title={HELP.alpha}>Alpha (ann.)</th><th title={HELP.beta}>Beta</th><th>Status</th><GroupSubHeads show={cols} /></tr>
      </thead>
      <tbody>{shown.map((r) => {
        const rep = r.report
        const w = rep?.week
        const si = rep?.since_inception
        const a = rep?.alpha_since_inception
        return <tr key={`${r.instance_key}-${r.mode}`} className="bm-click" onClick={() => onOpen(r.instance_key)}>
          <td><b>{r.name}</b><div className="sc-sub">{r.kind} · {r.instance_key}</div></td>
          <td className="sc-mono">{rep?.capital ? money(rep.capital, r.currency) : 'Not configured'}</td>
          {rep && rep.status === 'OK' ? <>
            <td className="sc-mono">{w ? <>{w.reference.slice(5)} → {w.end.slice(5)}<div className="sc-sub">{weekLabel(w)} · {w.days} d</div></> : '—'}</td>
            <td className={`sc-mono ${tone(w?.pnl)}`}>{money(w?.pnl, r.currency)}</td>
            <td className={`sc-mono ${tone(w?.return)}`}>{pct(w?.return)}</td>
            <td className={`sc-mono ${tone(w?.cagr)}`}>{pct(w?.cagr)}<sup title="One week annualised">*</sup></td>
            <td className={`sc-mono ${tone(w?.nifty_return)}`}>{pct(w?.nifty_return)}</td>
            <td className={`sc-mono ${tone(w?.nifty_cagr)}`}>{pct(w?.nifty_cagr)}</td>
            <td className={`sc-mono ${tone(w?.excess_return)}`}>{pct(w?.excess_return)}</td>
            <td className={`sc-mono ${tone(w?.cagr_difference)}`}>{pp(w?.cagr_difference)}</td>
            <WeekAlpha w={w} />
            <td className={`sc-mono ${indicative(si) ? 'sc-grey' : tone(si?.cagr)}`} title={`${si?.status} · ${si?.days} days annualised`}>{pct(si?.cagr)}{indicative(si) && <sup>*</sup>}</td>
            <td className={`sc-mono ${indicative(si) ? 'sc-grey' : tone(si?.nifty_cagr)}`} title={si?.status}>{pct(si?.nifty_cagr)}</td>
            <td className={`sc-mono ${tone(a?.alpha_annual)}`} title={`${a?.status} · n = ${a?.n}`}>{pct(a?.alpha_annual)}{a?.status !== 'OK' && <sup>*</sup>}</td>
            <td className="sc-mono" title={`${a?.status} · n = ${a?.n}`}>{num(a?.beta)}</td>
            <td className="sc-sub">{si?.status}</td>
            <GroupCells rep={rep} show={cols} />
          </> : <td colSpan={14 + groupWidth(cols)} className="sc-muted">{rep ? `${rep.status}${rep.notes.length ? `: ${rep.notes[0]}` : ''}` : 'Not scored yet for this date: press Recompute'}</td>}
          <td onClick={(e) => e.stopPropagation()}>
            <button className="button-secondary bm-small" disabled={recompute.isPending && recompute.variables === r.instance_key}
              onClick={() => recompute.mutate(r.instance_key)}>{recompute.isPending && recompute.variables === r.instance_key ? 'Queued…' : 'Recompute'}</button>
          </td>
        </tr>
      })}</tbody></table></div>}
    <p className="sc-muted">* Weekly CAGR is 7 days annualised and swings hard; since-inception CAGR and alpha carry the scorecard's data status (CAGR needs {'≥'} 90 days, alpha {'≥'} 60 daily returns to be "OK"). Hover for details.{hasBlocks && ' Risk, passive-index and peer figures are grey with * when their data status is not "OK" (indicative only). ThetaRules and Quantsapp are third-party backtests: compare structure with structure, never rank a backtest against live P&L; Quantsapp publishes rupee P&L for one lot, so it is compared per lot per year.'}</p>
  </section>
}

// ------------------------------------------------------------------------------------------- detail
function Detail({k, asOf, mode, onBack}: {k: string; asOf: string; mode: string; onBack: () => void}) {
  const q = useQuery(benchmarkQueries.instance(k, asOf, mode))
  const recompute = useRecompute(asOf)
  if (q.isLoading) return <Skeleton lines={10} height={420} />
  if (q.error || !q.data) return <ErrorState title="Strategy unavailable" error={q.error} onRetry={() => void q.refetch()} />
  const r = q.data.report
  return <div className="sc-detail">
    <div className="sc-row"><button className="button-secondary" onClick={onBack}>← All strategies</button>
      <button className="button-primary" disabled={recompute.isPending} onClick={() => recompute.mutate(k)}>{recompute.isPending ? 'Queued…' : 'Recompute this strategy'}</button>
      {recompute.isSuccess && <span className="sc-muted">Queued; refreshes shortly.</span>}</div>
    {!r ? <div className="sc-note sc-note-amber">This strategy has no scorecard result for {asOf || 'this date'} in {mode}. Press Recompute.</div> : <>
      <section className="panel sc-section">
        <h2>{r.name}</h2>
        <div className="sc-kv">
          <span>{r.kind} · {r.instance_key} · {r.mode}</span>
          <span>Capital <b>{r.capital ? money(r.capital, r.currency) : 'Not configured'}</b></span>
          <span>First fill <b>{dt(r.legs?.first_fill)}</b></span>
          <span>As of close <b>{r.as_of}</b></span>
          {r.legs?.marks_at && <span>Marks at <b>{dt(r.legs.marks_at)} ({r.legs.mark_quality})</b></span>}
          <span>Data tier <b>{r.data_tier ?? '—'}</b></span>
          {r.data_quality && <span>Carried-forward days <b className={r.data_quality.carried_forward_days ? 'sc-neg' : ''}>{r.data_quality.carried_forward_days}</b></span>}
          {r.data_quality && r.data_quality.nifty_missing_days !== null && <span>NIFTY closes missing <b className={r.data_quality.nifty_missing_days ? 'sc-neg' : ''}>{r.data_quality.nifty_missing_days}</b></span>}
        </div>
        {r.notes.map((n, i) => <div key={i} className="sc-note sc-note-amber">{n}</div>)}
      </section>
      {r.status !== 'OK' ? <div className="sc-note sc-note-amber">{r.status}</div> : <>
        <Comparison r={r} />
        {r.benchmarks_error && <div className="sc-note sc-note-amber">Benchmarks beyond NIFTY not computed: {r.benchmarks_error}</div>}
        <RiskSection r={r} />
        <VsIndexSection r={r} />
        <VsPeersSection r={r} />
        <AlphaSection r={r} />
        <Chart r={r} />
        <Weeks r={r} />
        <WhatIf r={r} />
      </>}
      {r.legs !== undefined && <LegsSection r={r} />}
    </>}
  </div>
}

function Comparison({r}: {r: Report}) {
  const si = r.since_inception!
  const w = r.week
  const years = (d: number | undefined) => (d === undefined ? '—' : (d / 365).toFixed(4))
  const rows: [string, string, string, string?][] = [
    ['Window start (close)', si.start, w?.reference ?? '—'],
    ['Window end (close)', si.end, w ? `${w.end} (${weekLabel(w)})` : '—'],
    ['Days', String(si.days), w ? String(w.days) : '—'],
    ['Years (days / 365)', years(si.days), years(w?.days)],
    ['Strategy P&L (net of fees, open legs marked)', money(si.pnl, r.currency), money(w?.pnl, r.currency), 'Realised net of fees + open legs marked to market (cumulative P&L at the close)'],
    ['Strategy return', pct(si.return, 3), pct(w?.return, 3), HELP.weekReturn],
    ['Strategy CAGR', `${pct(si.cagr)}${indicative(si) ? ' (indicative)' : ''}`, pct(w?.cagr), HELP.weekCagr],
    ['NIFTY 50 start level', level(si.nifty_start), level(w?.nifty_start)],
    ['NIFTY 50 end level', level(si.nifty_end), level(w?.nifty_end)],
    ['NIFTY 50 return', pct(si.nifty_return, 3), pct(w?.nifty_return, 3)],
    ['NIFTY 50 CAGR', `${pct(si.nifty_cagr)}${indicative(si) && si.nifty_cagr !== null ? ' (indicative)' : ''}`, pct(w?.nifty_cagr)],
    ['Excess return (strategy − NIFTY)', pct(si.excess_return, 3), pct(w?.excess_return, 3), HELP.excess],
    ['Strategy CAGR minus NIFTY CAGR', pp(si.cagr_difference), pp(w?.cagr_difference), HELP.cagrDiff],
    ['CAGR status', indicative(si) ? `${si.status}: ${si.days} days annualised, indicative only` : si.status, '7 days annualised (indicative)'],
  ]
  if (si.nifty_tri_start !== undefined) rows.splice(11, 0,
    ['NIFTY 50 TRI return (dividends reinvested)', pct(si.nifty_tri_return, 3), '—', 'Total return index over the same dates; the headline NIFTY figures and alpha stay on the price index'],
    ['NIFTY 50 TRI CAGR', `${pct(si.nifty_tri_cagr)}${indicative(si) && si.nifty_tri_cagr !== null && si.nifty_tri_cagr !== undefined ? ' (indicative)' : ''}`, '—'],
    ['Strategy CAGR minus NIFTY TRI CAGR', pp(si.cagr_difference_tri), '—'])
  return <section className="panel sc-section">
    <h3>Strategy vs NIFTY 50</h3>
    <div className="sc-scroll"><table className="sc-table bm-compare"><thead><tr><th /><th>Since first fill</th><th>Latest week</th></tr></thead>
      <tbody>{rows.map(([label, a, b, help]) => <tr key={label}><td title={help}>{label}</td><td className="sc-mono">{a}</td><td className="sc-mono">{b}</td></tr>)}</tbody></table></div>
    <p className="sc-muted">Same dates for both: every comparison is close to close. Since first fill starts at the close before the strategy's first trading day (the scorecard's starting point). The latest week is always 7 calendar days; days before the first trade count at the capital (no P&L yet), as in the analyst's sheet.</p>
  </section>
}

function AlphaRow({label, a}: {label: string; a: Alpha | null}) {
  if (!a) return null
  return <tr><td>{label}</td><td className="sc-mono">{a.n}</td><td className={`sc-mono ${tone(a.alpha_annual)}`}>{pct(a.alpha_annual)}</td>
    <td className="sc-mono">{a.alpha_daily === null ? '—' : `${(a.alpha_daily * 10000).toFixed(2)} bp`}</td>
    <td className="sc-mono">{num(a.beta, 3)}</td><td className="sc-mono">{num(a.r_squared, 3)}</td><td className="sc-mono">{num(a.alpha_t, 2)}</td>
    <td className={a.status === 'OK' ? '' : 'sc-grey'}>{a.status}</td></tr>
}

function AlphaSection({r}: {r: Report}) {
  return <section className="panel sc-section">
    <h3>Alpha and beta vs NIFTY 50 (Jensen)</h3>
    <div className="sc-scroll"><table className="sc-table"><thead><tr><th>Window</th><th>Daily returns (n)</th><th title={HELP.alpha}>Alpha (annual)</th>
      <th>Alpha (daily)</th><th title={HELP.beta}>Beta</th><th>R²</th><th title="Alpha ÷ its standard error; |t| above about 2 means unlikely to be luck">Alpha t-stat</th><th>Status</th></tr></thead>
      <tbody><AlphaRow label="Since inception" a={r.alpha_since_inception} /><AlphaRow label="Last 60 trading days (~12 weeks)" a={r.alpha_recent} /></tbody></table></div>
    <p className="sc-muted">(strategy − risk-free) = α + β × (NIFTY − risk-free), daily, OLS; annual α = daily α × 252. With few days alpha is noise: it is "OK" from 60 daily returns. For option-selling strategies β is near 0, so alpha is close to the return above the risk-free rate.</p>
  </section>
}

function Chart({r}: {r: Report}) {
  const s = r.series || []
  if (s.length < 2) return null
  return <section className="panel sc-chart"><Suspense fallback={<Skeleton lines={4} height={280} />}>
    <PlotlyChart style={{height: 280}} data={[
      {x: s.map((p) => p.date), y: s.map((p) => p.strategy_index), type: 'scatter', mode: 'lines+markers', name: `${r.name} (NAV)`},
      {x: s.map((p) => p.date), y: s.map((p) => p.nifty_index), type: 'scatter', mode: 'lines+markers', name: 'NIFTY 50', line: {dash: 'dot'}}]}
      layout={{title: {text: 'Strategy vs NIFTY 50 (both = 100 at the start)'}, margin: {l: 60, r: 20, t: 36, b: 36}}} />
  </Suspense></section>
}

function Weeks({r}: {r: Report}) {
  // New backend: the rolling "Last 7 days" row leaves the table and the current week gets its Monday-to-date row.
  const split = r.monday_to_date !== undefined
  const last7 = split ? (r.weeks || []).find((w) => w.window === 'Last 7 days') : undefined
  const rows = split ? [...(r.weeks || []).filter((w) => w.window !== 'Last 7 days'), ...(r.monday_to_date ? [r.monday_to_date] : [])] : (r.weeks || [])
  const weeks = [...rows].reverse()
  return <section className="panel sc-section">
    <h3>Week by week</h3>
    {!weeks.length ? <p className="sc-muted">No weeks yet.</p> :
      <div className="sc-scroll"><table className="sc-table"><thead><tr><th>Week</th><th>From close</th><th>To close</th><th>Days</th><th>State</th>
        <th>P&L</th><th title={HELP.weekReturn}>Return</th><th title={HELP.weekCagr}>Weekly CAGR</th><th>NIFTY start</th><th>NIFTY end</th>
        <th title={HELP.nifty}>NIFTY return</th><th>NIFTY CAGR</th><th title={HELP.excess}>Excess</th><th title={HELP.cagrDiff}>CAGR diff</th>
        <th title={HELP.weekAlpha}>Alpha (β-adj.)</th></tr></thead>
        <tbody>{weeks.map((w: Week) => <tr key={w.week}>
          <td>{w.week}</td><td className="sc-mono">{w.reference}</td><td className="sc-mono">{w.end}</td><td className="sc-mono">{w.days}</td>
          <td className={w.state === 'Complete' ? '' : 'sc-grey'}>{weekLabel(w)}</td>
          <td className={`sc-mono ${tone(w.pnl)}`}>{money(w.pnl, r.currency)}</td>
          <td className={`sc-mono ${tone(w.return)}`}>{pct(w.return, 3)}</td><td className={`sc-mono ${tone(w.cagr)}`}>{pct(w.cagr)}</td>
          <td className="sc-mono">{level(w.nifty_start)}</td><td className="sc-mono">{level(w.nifty_end)}</td>
          <td className={`sc-mono ${tone(w.nifty_return)}`}>{pct(w.nifty_return, 3)}</td><td className={`sc-mono ${tone(w.nifty_cagr)}`}>{pct(w.nifty_cagr)}</td>
          <td className={`sc-mono ${tone(w.excess_return)}`}>{pct(w.excess_return, 3)}</td><td className={`sc-mono ${tone(w.cagr_difference)}`}>{pp(w.cagr_difference)}</td>
          <WeekAlpha w={w} digits={3} /></tr>)}</tbody></table></div>}
    {last7 && <p className="sc-muted">Last 7 days (the sheet's one-week window, overlaps the previous week so it is not in the table): {last7.reference} → {last7.end}, P&L <b className={tone(last7.pnl)}>{money(last7.pnl, r.currency)}</b>, return {pct(last7.return, 3)}, CAGR {pct(last7.cagr)}, NIFTY {pct(last7.nifty_return, 3)}, alpha {pct(last7.alpha, 3)}{alphaWeak(last7) && '*'}.</p>}
    <p className="sc-muted">Complete weeks run close to close, from the last close of the previous week to the last trading day of this week (7 days). The current week is shown from Monday: it runs from the previous week's last close to the last scored day, is not annualised, and the P&L column adds up to the cumulative P&L. Days before the first trade count at the capital (no P&L yet).{(r.weeks || []).some(alphaWeak) && ' * The weekly alpha uses the since-inception beta, which has too little data to be "OK".'}</p>
  </section>
}

function CapitalBlock({title, t, currency}: {title: string; t: CapitalTable | null | undefined; currency: string}) {
  if (!t) return null
  return <div className="bm-capital">
    <h4>{title}</h4>
    {!t.rows.length ? <p className="sc-muted">{t.text}</p> : <>
      <table className="sc-table"><thead><tr><th>Starting capital</th><th>Strategy CAGR</th><th>NIFTY 50 CAGR</th><th>Difference</th></tr></thead>
        <tbody>{t.rows.map((x) => <tr key={x.capital} className={x.configured ? 'bm-configured' : ''}>
          <td className="sc-mono">{money(x.capital, currency)}{x.configured && <span className="sc-sub"> (configured)</span>}</td>
          <td className={`sc-mono ${tone(x.strategy_cagr)}`}>{pct(x.strategy_cagr)}</td><td className="sc-mono">{pct(x.nifty_cagr)}</td>
          <td className={`sc-mono ${tone(x.difference)}`}>{pp(x.difference)}</td></tr>)}</tbody></table>
      <p className="sc-muted">{currency === 'INR' ? t.text.replace(/about ([\d,]+)/, 'about ₹$1') : t.text}</p></>}
  </div>
}

function WhatIf({r}: {r: Report}) {
  const w = r.what_if_capital
  if (!w) return null
  return <section className="panel sc-section">
    <h3>CAGR by starting capital (what-if)</h3>
    <p className="sc-muted">The same rupee P&L over the same window on other starting capitals: CAGR = (1 + P&L ÷ capital)^(365 / days) − 1. The configured capital is the real one; the other rows answer "what if this P&L had been earned on ₹X".</p>
    <div className="bm-capital-grid">
      <CapitalBlock title={`Latest week (${r.week?.days ?? '—'} days)`} t={w.week} currency={r.currency} />
      <CapitalBlock title={`Since first fill (${r.since_inception?.days ?? '—'} days${indicative(r.since_inception) ? ', indicative' : ''})`} t={w.since_inception} currency={r.currency} />
    </div>
  </section>
}

function LegsSection({r}: {r: Report}) {
  const l = r.legs
  if (!l) return <section className="panel sc-section"><h3>Running P&L and legs</h3><p className="sc-muted">
    {r.instance_key.startsWith('engine:') ? 'Strategy Engine positions: see the Strategy Engine page for its legs.' : 'Legs not available.'}</p></section>
  const open = l.rows.filter((x) => x.status === 'Open')
  return <section className="panel sc-section">
    <h3>Running P&L and legs</h3>
    <div className="sc-kv">
      <span>Running P&L <b className={tone(l.running_pnl)}>{money(l.running_pnl, r.currency)}</b></span>
      <span>= realised net of fees <b>{money(l.realised_net, r.currency)}</b></span>
      <span>+ open legs marked to market <b>{money(l.unrealised, r.currency)}</b></span>
      <span>Marks <b>{l.mark_quality ?? '—'}</b> at <b>{dt(l.marks_at)}</b></span>
    </div>
    {open.length > 0 && !l.marks_per_leg && <div className="sc-note sc-note-amber">Per-leg marks are recorded from the next scorecard snapshot on; the total unrealised above is already marked at bid / ask.</div>}
    {l.mark_quality === 'STALE' && <div className="sc-note sc-note-amber">Marks are stale (no fresh two-sided quote): the unrealised P&L is carried from the last good mark.</div>}
    <div className="sc-scroll"><table className="sc-table"><thead><tr><th>Leg</th><th>Expiry</th><th>Strike</th><th>Type</th><th>Qty</th><th>Avg price</th>
      <th title="Executable side: longs at the bid, shorts at the ask; closed legs show the last fill price">Mark</th><th>Status</th><th>Unrealised</th><th>Realised net</th></tr></thead>
      <tbody>{l.rows.map((x) => <tr key={x.instrument_id}>
        <td className="sc-mono">{x.symbol}</td><td className="sc-mono">{x.expiry ?? '—'}</td><td className="sc-mono">{x.strike ?? '—'}</td><td>{x.type || '—'}</td>
        <td className="sc-mono">{x.quantity}</td><td className="sc-mono">{num(x.average)}</td>
        <td className="sc-mono">{num(x.mark)}{x.status === 'Open' && x.mark_fresh === false && <sup title="stale quote">*</sup>}</td>
        <td>{x.status}</td><td className={`sc-mono ${tone(x.unrealised)}`}>{money(x.unrealised, r.currency)}</td>
        <td className={`sc-mono ${tone(x.realised_net)}`}>{money(x.realised_net, r.currency)}</td></tr>)}
        <tr className="bm-total"><td colSpan={8}>Total</td>
          <td className="sc-mono">{money(l.unrealised, r.currency)}</td><td className="sc-mono">{money(l.realised_net, r.currency)}</td></tr></tbody></table></div>
    <p className="sc-muted">From the strategy's own attributed fills (the same books as its P&L panel), net of this strategy's commissions. Open legs marked at the executable bid / ask of the scorecard snapshot.</p>
  </section>
}
