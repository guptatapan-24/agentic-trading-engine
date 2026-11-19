import {lazy, Suspense, useMemo, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {useSearchParams} from 'react-router-dom'
import {ErrorState, Skeleton} from '../../components/ui'
import {downloadUrl, post, scorecardQueries} from './queries'
import {MEASURE_KEYS, type Measure, type Result, type SummaryRow} from './types'
import './scorecard.css'

const PlotlyChart = lazy(() => import('../../components/charts/PlotlyChart'))

const SHORT: Record<string, string> = {
  cagr: 'CAGR', absolute_return: 'Abs. return', calmar: 'Calmar', max_drawdown: 'Max DD', longest_underwater: 'Under water',
  sharpe: 'Sharpe', sortino: 'Sortino', volatility: 'Vol', cvar_95_weekly: 'CVaR 95% wk', profit_factor: 'Profit factor',
  win_rate: 'Win rate', expectancy: 'Expectancy', cost_drag: 'Cost drag',
}
const EXPLAIN: Record<string, string> = {
  cagr: 'Compound annual growth of equity on allocated capital (365-day year).',
  absolute_return: 'Total change in equity over the period.',
  calmar: 'CAGR divided by the maximum drawdown.',
  max_drawdown: 'Largest fall from a previous equity peak.',
  longest_underwater: 'Longest run of trading days below a previous peak.',
  sharpe: 'Average daily excess return over its volatility, annualised (252 days).',
  sortino: 'Like Sharpe, but only downside moves count as risk.',
  volatility: 'Standard deviation of daily returns, annualised.',
  cvar_95_weekly: 'Average of the worst 5% of weeks.',
  profit_factor: 'Sum of winning trades divided by the sum of losing trades (net of fees).',
  win_rate: 'Share of closed trades that made money after fees.',
  expectancy: 'Average net P&L per closed trade.',
  cost_drag: 'Fees as a share of gross trading P&L.',
}

export function fmt(m: Measure | undefined, currency = ''): string {
  if (!m || m.value === null || m.value === undefined) return '—'
  if (m.value === 'inf') return '∞'
  if (typeof m.value === 'string') return m.value
  const v = m.value
  if (m.unit === 'fraction') return `${(v * 100).toFixed(1)}%`
  if (m.unit === 'ratio') return v.toFixed(2)
  if (m.unit === 'money') return `${currency === 'INR' ? '₹' : currency + ' '}${Math.round(v).toLocaleString('en-IN')}`
  return `${Math.round(v)} ${m.unit}`
}

function money(v: number | null | undefined, currency = 'INR') {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return `${currency === 'INR' ? '₹' : currency + ' '}${v.toLocaleString('en-IN', {maximumFractionDigits: 2})}`
}

export function Cell({m, currency}: {m?: Measure; currency: string}) {
  if (!m) return <td className="sc-cell sc-grey">—</td>
  const ok = m.status === 'OK'
  const tone = !ok ? 'sc-grey' : m.rating === 'Healthy' ? 'sc-healthy' : m.rating === 'Look closer' ? 'sc-closer' : m.rating === 'Red flag' ? 'sc-red' : ''
  const tip = `${m.label}: ${m.status}${m.rating && m.rating !== 'n/a' ? ` · ${m.rating}` : ''}${m.rule ? `\nRule: ${m.rule}` : ''}`
  return <td className={`sc-cell ${tone}`} title={tip}>{fmt(m, currency)}{!ok && <sup>*</sup>}</td>
}

export function ScorecardPage() {
  const [params, setParams] = useSearchParams()
  const asOf = params.get('as_of') || ''
  const mode = (params.get('mode') || 'PAPER').toUpperCase()
  const open = params.get('instance')
  const view = params.get('view') || 'overview'
  const set = (k: string, v: string | null) => { const p = new URLSearchParams(params); if (v) p.set(k, v); else p.delete(k); setParams(p, {replace: true}) }
  const queryClient = useQueryClient()
  const q = useQuery(scorecardQueries.summary(asOf, mode))
  const runNow = useMutation({mutationFn: () => post('run/', asOf ? {as_of: asOf} : {}),
    onSuccess: () => setTimeout(() => void queryClient.invalidateQueries({queryKey: ['scorecard']}), 5000)})
  const s = q.data

  return <div className="sc-page">
    <header className="panel sc-header">
      <div className="sc-title"><span>Finflock / Trading</span><h1>Strategy Scorecard</h1>
        <p>Risk measures per strategy from the engine's own fills and marks, official as of the last completed session's close.</p></div>
      <div className="sc-controls">
        <label>As of <input type="date" value={asOf || s?.as_of || ''} onChange={(e) => set('as_of', e.target.value)} /></label>
        <div className="sc-segment" role="group" aria-label="Mode">{['PAPER', 'LIVE'].map((m) =>
          <button key={m} className={mode === m ? 'active' : ''} onClick={() => set('mode', m)}>{m}</button>)}</div>
        <button className="button-secondary" onClick={() => set('view', view === 'admin' ? null : 'admin')}>{view === 'admin' ? 'Back to scorecard' : 'Admin'}</button>
        <button className="button-primary" disabled={runNow.isPending} onClick={() => runNow.mutate()}>{runNow.isPending ? 'Queued…' : asOf ? `Re-run ${asOf}` : 'Run now'}</button>
      </div>
      {s && <div className="sc-strip">
        <span>Last run <b>{s.last_run ? `${s.last_run.status} · ${s.last_run.as_of} · ${s.last_run.finished_at?.slice(0, 16).replace('T', ' ') ?? 'running'}` : 'none yet'}</b></span>
        <span>Risk-free <b>{Object.entries(s.settings.risk_free).map(([c, v]) => `${c} ${(v * 100).toFixed(2)}%`).join(' · ') || 'not set'}</b></span>
        <span>Thresholds <b>CAGR {s.settings.min_days_cagr} d · returns {s.settings.min_returns} · weeks {s.settings.min_weeks_tail} · trades {s.settings.min_trades}</b></span>
      </div>}
    </header>
    {runNow.isSuccess && <div className="sc-note">Run queued in the scorecard worker; results appear when it finishes.</div>}
    {runNow.error && <div className="sc-note sc-note-red">{(runNow.error as Error).message}</div>}
    {s?.banners.map((b, i) => <div key={i} className={`sc-note ${b.level === 'RED' ? 'sc-note-red' : 'sc-note-amber'}`}>{b.text}</div>)}
    {q.isLoading && <Skeleton lines={8} height={360} />}
    {q.error && <ErrorState title="Scorecard unavailable" error={q.error} onRetry={() => void q.refetch()} />}
    {s && view === 'admin' && <Admin rows={s.rows} />}
    {s && view !== 'admin' && !open && <Overview rows={s.rows} onOpen={(k) => set('instance', k)} />}
    {s && view !== 'admin' && open && <Detail k={open} asOf={asOf || s.as_of || ''} mode={mode} onBack={() => set('instance', null)} />}
  </div>
}

function Overview({rows, onOpen}: {rows: SummaryRow[]; onOpen: (k: string) => void}) {
  const [search, setSearch] = useState('')
  const [kind, setKind] = useState('ALL')
  const [filter, setFilter] = useState('ALL')
  const kinds = useMemo(() => Array.from(new Set(rows.map((r) => r.kind))).sort(), [rows])
  const shown = rows.filter((r) => (!search || `${r.name} ${r.kind}`.toLowerCase().includes(search.toLowerCase()))
    && (kind === 'ALL' || r.kind === kind)
    && (filter === 'ALL' || (filter === 'RED' && r.result && Object.values(r.result.measures).some((m) => m.status === 'OK' && m.rating === 'Red flag'))
      || (filter === 'DQ' && r.result && (!r.result.data_quality.reconciliation?.ok || (r.result.data_quality.stale_marks ?? 0) > 0
        || (r.result.data_quality.carried_forward_days ?? 0) > 0 || r.result.data_quality.close_snapshot_missing))))
  return <>
    <Today />
    <section className="panel sc-section">
      <div className="sc-row">
        <input aria-label="Search" placeholder="Search strategy" value={search} onChange={(e) => setSearch(e.target.value)} />
        <select aria-label="Strategy type" value={kind} onChange={(e) => setKind(e.target.value)}><option value="ALL">All strategy types</option>
          {kinds.map((k) => <option key={k}>{k}</option>)}</select>
        <div className="sc-segment">{[['ALL', 'All'], ['RED', 'Instances with a Red flag'], ['DQ', 'Data-quality issues']].map(([k, l]) =>
          <button key={k} className={filter === k ? 'active' : ''} onClick={() => setFilter(k)}>{l}</button>)}</div>
        <span className="sc-muted">* = not enough data to rate (hover for the status and rule)</span>
      </div>
      {!shown.length ? <p className="sc-muted">No strategies match.</p> :
        <div className="sc-scroll"><table className="sc-table"><thead><tr><th>Strategy</th><th>Mode</th><th>Capital</th><th>Tier</th><th>Trades</th>
          {MEASURE_KEYS.map((k) => <th key={k}>{SHORT[k]}</th>)}</tr></thead>
          <tbody>{shown.map((r) => <tr key={`${r.instance_key}-${r.mode}`} onClick={() => onOpen(r.instance_key)}>
            <td><b>{r.name}</b><div className="sc-sub">{r.kind} · {r.instance_key}</div></td><td>{r.mode}</td>
            <td className="sc-mono">{r.result ? (r.result.capital ? money(r.result.capital, r.currency) : 'Not configured') : '—'}</td>
            <td>{r.result?.data_tier ?? '—'}</td>
            <td className="sc-mono">{r.result ? `${r.result.trades.closed ?? 0} / ${r.result.trades.open ?? 0} open` : '—'}</td>
            {r.result && !r.result.error ? MEASURE_KEYS.map((k) => <Cell key={k} m={r.result!.measures[k]} currency={r.currency} />)
              : <td colSpan={MEASURE_KEYS.length} className="sc-muted">{r.result?.error || 'No trades recorded yet'}</td>}
          </tr>)}</tbody></table></div>}
    </section>
  </>
}

function Today() {
  const q = useQuery(scorecardQueries.today())
  if (!q.data || !q.data.rows.length) return null
  return <section className="panel sc-section sc-today">
    <h3>Today so far · {q.data.label}</h3>
    <div className="sc-today-row">{q.data.rows.map((r) => <span key={`${r.instance_key}-${r.mode}`} title={`${r.mark_quality} · ${r.ts}`}>
      {r.instance_key} {r.mode}: <b className={r.running_pnl >= 0 ? 'sc-pos' : 'sc-neg'}>{money(r.running_pnl, r.currency)}</b>{r.mark_quality === 'STALE' ? ' (stale)' : ''}</span>)}</div>
  </section>
}

function Detail({k, asOf, mode, onBack}: {k: string; asOf: string; mode: string; onBack: () => void}) {
  const q = useQuery(scorecardQueries.instance(k, asOf, mode))
  if (q.isLoading) return <Skeleton lines={8} height={420} />
  if (q.error || !q.data) return <ErrorState title="Strategy unavailable" error={q.error} onRetry={() => void q.refetch()} />
  const {result: r, equity, trades, history, capital_history} = q.data
  return <div className="sc-detail">
    <div className="sc-row"><button className="button-secondary" onClick={onBack}>← All strategies</button>
      {r && <><a className="button-secondary" href={downloadUrl(k, 'trades', asOf, mode)}>Trades CSV</a>
        <a className="button-secondary" href={downloadUrl(k, 'equity', asOf, mode)}>Equity CSV</a></>}</div>
    {!r ? <section className="panel sc-section"><p className="sc-muted">No result for this strategy as of {asOf || 'the latest run'} in {mode}. No trades recorded yet.</p></section> : <>
      <section className="panel sc-section">
        <h2>{r.name}</h2>
        <p className="sc-muted">{r.kind} · {r.mode} · {r.currency} · tier {r.data_tier ?? '—'} ({r.trade_source}) · run {r.run_id}</p>
        {r.error && <div className="sc-note sc-note-red">{r.error}</div>}
        <div className="sc-kv">
          <span>Capital <b>{r.capital ? money(r.capital, r.currency) : 'Not configured'}</b></span>
          <span>Period <b>{r.period.first_day ?? '—'} → {r.period.last_day ?? '—'} ({r.period.calendar_days ?? 0} days)</b></span>
          <span>Daily returns <b>{r.period.daily_returns ?? 0}</b></span><span>Weekly returns <b>{r.period.weekly_returns ?? 0}</b></span>
          <span>Trades <b>{r.trades.closed ?? 0} closed, {r.trades.open ?? 0} open</b></span>
          <span>Time in market <b>{r.data_quality.time_in_market == null ? '—' : `${(r.data_quality.time_in_market * 100).toFixed(0)}%`}</b></span>
        </div>
        {capital_history.length > 0 && <p className="sc-muted">Capital history: {capital_history.map((c) => `${c.effective_from} ${money(c.capital, r.currency)} (${c.source})`).join(' · ')}</p>}
        {r.notes.map((n, i) => <div key={i} className="sc-note">{n}</div>)}
      </section>
      <section className="sc-cards">{MEASURE_KEYS.map((key) => <MeasureCard key={key} k={key} m={r.measures[key]} r={r} />)}</section>
      {equity.length > 0 && <Charts r={r} equity={equity} />}
      <section className="panel sc-section">
        <h3>Trades</h3>
        {!trades.length ? <p className="sc-muted">No trades recorded yet.</p> :
          <div className="sc-scroll"><table className="sc-table"><thead><tr><th>Entry</th><th>Exit</th><th>Structure</th><th>Status</th><th>Gross</th><th>Fees</th>
            <th>Net</th><th>Days</th><th>Credit</th><th>Exit reason</th><th>Open P&amp;L</th><th>Source</th><th>Note</th></tr></thead>
            <tbody>{trades.map((t, i) => <tr key={i}><td>{t.entry_time?.slice(0, 16).replace('T', ' ')}</td><td>{t.exit_time?.slice(0, 16).replace('T', ' ') ?? '—'}</td>
              <td>{t.structure}</td><td>{t.status}</td><td className="sc-mono">{money(t.pnl_gross, r.currency)}</td><td className="sc-mono">{money(t.fees, r.currency)}</td>
              <td className={`sc-mono ${(t.pnl_net ?? 0) >= 0 ? 'sc-pos' : 'sc-neg'}`}>{money(t.pnl_net, r.currency)}</td><td className="sc-mono">{t.days_held?.toFixed(1) ?? '—'}</td>
              <td className="sc-mono">{money(t.credit, r.currency)}</td><td className="sc-sub">{t.exit_reason || '—'}</td>
              <td className="sc-mono">{t.status === 'open' ? money(t.unrealised_at_last_mark, r.currency) : '—'}</td><td className="sc-sub">{t.source}</td>
              <td className="sc-sub">{t.note}</td></tr>)}</tbody></table></div>}
      </section>
      <section className="panel sc-section">
        <h3>Data quality</h3>
        <table className="sc-table"><tbody>
          <tr><td>Bar coverage</td><td className="sc-mono">{r.data_quality.bars_evaluated ?? '—'} / {r.data_quality.bars_expected ?? '—'} ({r.data_quality.bar_coverage == null ? '—' : `${(r.data_quality.bar_coverage * 100).toFixed(1)}%`})</td></tr>
          <tr><td>Not evaluated bars · duplicate rows</td><td className="sc-mono">{r.data_quality.not_evaluated_bars ?? 0} · {r.data_quality.duplicate_rows ?? 0}</td></tr>
          <tr><td>Carried-forward days · stale marks</td><td className="sc-mono">{r.data_quality.carried_forward_days ?? 0} · {r.data_quality.stale_marks ?? 0}</td></tr>
          <tr><td>Close snapshot missing</td><td>{r.data_quality.close_snapshot_missing ? 'yes' : 'no'}</td></tr>
          <tr><td>Unattributed fills on the account</td><td className="sc-mono">{r.data_quality.unattributed_fills ?? 0}</td></tr>
          <tr><td>Trade-source mismatch</td><td>{r.data_quality.trade_source_mismatch || 'none'}</td></tr>
          <tr><td>Reconciliation</td><td className={r.data_quality.reconciliation?.ok === false ? 'sc-neg' : ''}>
            {r.data_quality.reconciliation ? `${r.data_quality.reconciliation.ok ? 'OK' : 'UNRECONCILED'} · engine ${money(r.data_quality.reconciliation.engine_realised_net, r.currency)} · recorded ${money(r.data_quality.reconciliation.recorded_realised_net, r.currency)} (${r.data_quality.reconciliation.basis})` : '—'}</td></tr>
        </tbody></table>
      </section>
      {history.length > 1 && <section className="panel sc-section"><h3>Measures over time</h3>
        <div className="sc-scroll"><table className="sc-table"><thead><tr><th>As of</th>{MEASURE_KEYS.map((x) => <th key={x}>{SHORT[x]}</th>)}</tr></thead>
          <tbody>{history.map((h) => <tr key={h.as_of}><td>{h.as_of}</td>{MEASURE_KEYS.map((x) => <td key={x} className="sc-mono">
            {fmt({...r.measures[x], value: h.values[x] ?? null} as Measure, r.currency)}</td>)}</tr>)}</tbody></table></div></section>}
    </>}
  </div>
}

function MeasureCard({k, m, r}: {k: string; m?: Measure; r: Result}) {
  if (!m) return null
  const ok = m.status === 'OK'
  const tone = !ok ? 'sc-grey' : m.rating === 'Healthy' ? 'sc-healthy' : m.rating === 'Look closer' ? 'sc-closer' : m.rating === 'Red flag' ? 'sc-red' : ''
  return <div className={`panel sc-card ${tone}`}>
    <span>{m.label}</span><strong>{fmt(m, r.currency)}</strong>
    <small>{m.status}{m.rating && m.rating !== 'n/a' ? ` · ${m.rating}` : ''}</small>
    {k === 'max_drawdown' && r.drawdown_dates.peak && <small>Peak {r.drawdown_dates.peak} · trough {r.drawdown_dates.trough} · {r.drawdown_dates.recovered ? `recovered ${r.drawdown_dates.recovered}` : 'not recovered'}</small>}
    <p>{EXPLAIN[k]}{m.rule ? ` ${m.rule}` : ''}</p>
  </div>
}

function Charts({r, equity}: {r: Result; equity: {date: string; pnl: number; capital: number | null; nav: number | null; daily_return: number | null}[]}) {
  const dates = equity.map((e) => e.date)
  const nav = equity.map((e) => e.nav)
  let peak = -Infinity
  const dd = nav.map((v) => { if (v == null) return null; peak = Math.max(peak, v); return (v / peak - 1) * 100 })
  const daily = equity.map((e, i) => (i === 0 ? e.pnl : e.pnl - equity[i - 1].pnl))
  const cvar = r.measures.cvar_95_weekly?.value
  return <section className="sc-charts">
    <Suspense fallback={<Skeleton lines={4} height={260} />}>
      {r.capital && <div className="panel sc-chart"><PlotlyChart style={{height: 260}} data={[
        {x: dates, y: nav, type: 'scatter', mode: 'lines', name: 'Equity (time-weighted)'},
        {x: dates, y: equity.map((e) => e.capital), type: 'scatter', mode: 'lines', name: 'Capital', line: {dash: 'dot'}}]}
        layout={{title: {text: 'Equity'}, margin: {l: 60, r: 20, t: 36, b: 36}}} /></div>}
      {r.capital && <div className="panel sc-chart"><PlotlyChart style={{height: 200}} data={[{x: dates, y: dd, type: 'scatter', fill: 'tozeroy', name: 'Drawdown %'}]}
        layout={{title: {text: 'Drawdown (%)'}, margin: {l: 60, r: 20, t: 36, b: 36}}} /></div>}
      <div className="panel sc-chart"><PlotlyChart style={{height: 220}} data={[{x: dates, y: daily, type: 'bar', name: 'Daily P&L'}]}
        layout={{title: {text: 'Daily P&L'}, margin: {l: 60, r: 20, t: 36, b: 36}}} /></div>
      {r.capital && <div className="panel sc-chart"><PlotlyChart style={{height: 220}} data={[{x: weeklyReturns(equity).map((v) => v * 100), type: 'histogram', name: 'Weekly return %'}]}
        layout={{title: {text: 'Weekly returns (%)'}, margin: {l: 60, r: 20, t: 36, b: 36},
          shapes: typeof cvar === 'number' ? [{type: 'line', x0: cvar * 100, x1: cvar * 100, y0: 0, y1: 1, yref: 'paper', line: {dash: 'dash', color: '#e5484d'}}] : []}} /></div>}
    </Suspense>
  </section>
}

function weeklyReturns(equity: {date: string; nav: number | null}[]): number[] {
  // Last NAV of each Friday-ending week, as the backend's W-FRI resample; display only.
  const byWeek = new Map<string, number>()
  equity.forEach((e) => {
    if (e.nav == null) return
    const d = new Date(`${e.date}T00:00:00`)
    const fri = new Date(d); fri.setDate(d.getDate() + ((5 - d.getDay() + 7) % 7))
    byWeek.set(fri.toISOString().slice(0, 10), e.nav)
  })
  const v = Array.from(byWeek.values())
  return v.slice(1).map((x, i) => x / v[i] - 1)
}

function Admin({rows}: {rows: SummaryRow[]}) {
  const queryClient = useQueryClient()
  const settings = useQuery(scorecardQueries.settings())
  const [year, setYear] = useState(new Date().getFullYear())
  const cal = useQuery(scorecardQueries.calendar(year))
  const [cap, setCap] = useState({instance_key: '', capital: '', effective_from: new Date().toISOString().slice(0, 10)})
  const [rf, setRf] = useState('')
  const [day, setDay] = useState({date: '', is_trading_day: false, name: '', session_close: ''})
  const [rerun, setRerun] = useState('')
  const act = useMutation({mutationFn: ({path, body}: {path: string; body: Record<string, unknown>}) => post(path, body),
    onSuccess: () => void queryClient.invalidateQueries({queryKey: ['scorecard']})})
  return <div className="sc-admin">
    <section className="panel sc-section">
      <h3>Capital per strategy</h3>
      <p className="sc-muted">The denominator of every return measure. A change is a cash flow from its date; past returns are not rewritten.</p>
      <div className="sc-row">
        <select aria-label="Strategy" value={cap.instance_key} onChange={(e) => setCap({...cap, instance_key: e.target.value})}>
          <option value="">Choose a strategy</option>{Array.from(new Map(rows.map((r) => [r.instance_key, r])).values()).map((r) =>
            <option key={r.instance_key} value={r.instance_key}>{r.name} ({r.instance_key})</option>)}</select>
        <input aria-label="Capital" type="number" min="1" placeholder="Capital" value={cap.capital} onChange={(e) => setCap({...cap, capital: e.target.value})} />
        <input aria-label="Effective from" type="date" value={cap.effective_from} onChange={(e) => setCap({...cap, effective_from: e.target.value})} />
        <button className="button-primary" disabled={!cap.instance_key || !(Number(cap.capital) > 0) || act.isPending}
          onClick={() => act.mutate({path: 'capital/', body: {...cap, capital: Number(cap.capital)}})}>Save capital</button>
      </div>
    </section>
    <section className="panel sc-section">
      <h3>Risk-free rate and thresholds</h3>
      {settings.data && <>
        <p className="sc-muted">INR risk-free {(settings.data.settings.risk_free.INR * 100).toFixed(2)}% · minimum days CAGR {settings.data.settings.min_days_cagr} ·
          daily returns {settings.data.settings.min_returns} · weeks {settings.data.settings.min_weeks_tail} · trades {settings.data.settings.min_trades}</p>
        <div className="sc-row"><input aria-label="INR risk-free %" type="number" step="0.01" placeholder="INR risk-free % (e.g. 5.30)" value={rf} onChange={(e) => setRf(e.target.value)} />
          <button className="button-secondary" disabled={!rf || act.isPending}
            onClick={() => act.mutate({path: 'settings/', body: {risk_free: {...settings.data!.settings.risk_free, INR: Number(rf) / 100}}})}>Save rate</button></div>
        {settings.data.audit.length > 0 && <p className="sc-muted">Last change: {settings.data.audit[0].key} by {settings.data.audit[0].actor} at {settings.data.audit[0].at.slice(0, 16)}</p>}
      </>}
    </section>
    <section className="panel sc-section">
      <h3>Re-run a date</h3>
      <div className="sc-row"><input aria-label="Re-run date" type="date" value={rerun} onChange={(e) => setRerun(e.target.value)} />
        <button className="button-secondary" disabled={!rerun || act.isPending} onClick={() => act.mutate({path: 'run/', body: {as_of: rerun}})}>Re-run</button></div>
    </section>
    <section className="panel sc-section">
      <div className="sc-row"><h3>NSE trading calendar</h3>
        <select aria-label="Year" value={year} onChange={(e) => setYear(Number(e.target.value))}>{[year - 1, year, year + 1].map((y) => <option key={y}>{y}</option>)}</select></div>
      <div className="sc-row">
        <input aria-label="Calendar date" type="date" value={day.date} onChange={(e) => setDay({...day, date: e.target.value})} />
        <label><input type="checkbox" checked={day.is_trading_day} onChange={(e) => setDay({...day, is_trading_day: e.target.checked})} /> trading day</label>
        <input aria-label="Session close" placeholder="Close HH:MM" value={day.session_close} onChange={(e) => setDay({...day, session_close: e.target.value})} />
        <input aria-label="Name" placeholder="Holiday name" value={day.name} onChange={(e) => setDay({...day, name: e.target.value})} />
        <button className="button-secondary" disabled={!day.date || act.isPending} onClick={() => act.mutate({path: 'calendar/', body: day})}>Save day</button>
      </div>
      {cal.data && <div className="sc-scroll sc-cal"><table className="sc-table"><thead><tr><th>Date</th><th>Trading</th><th>Close</th><th>Kind</th><th>Name</th><th>Source</th><th>Conflict</th></tr></thead>
        <tbody>{cal.data.rows.filter((d) => d.kind !== 'WEEKEND').map((d) => <tr key={d.date} className={d.is_trading_day ? '' : 'sc-holiday'}>
          <td>{d.date}</td><td>{d.is_trading_day ? 'yes' : 'no'}</td><td>{d.session_close ?? '—'}</td><td>{d.kind}</td><td>{d.name}</td><td className="sc-sub">{d.source}</td>
          <td className="sc-neg">{d.conflict}</td></tr>)}</tbody></table></div>}
    </section>
    {act.error && <div className="sc-note sc-note-red">{(act.error as Error).message}</div>}
    {act.isSuccess && <div className="sc-note">Saved.</div>}
  </div>
}
