// Benchmarks beyond NIFTY on the Weekly CAGR page (Backend/docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8): risk, NIFTY TRI,
// passive NIFTY weekly indices, published peers (refreshed daily), the risk / return chart, downloads and their Admin.
import {lazy, Suspense, useMemo, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {Skeleton} from '../../components/ui'
import {post} from '../scorecard/queries'
import {download, flatten, money, num, pct, pp, toCsv, tone} from './format'
import {benchmarkQueries} from './queries'
import type {BenchmarkSummary, IndexTrade, Num, Peer, PeerRefresh, Report, RiskMeasure} from './types'

const PlotlyChart = lazy(() => import('../../components/charts/PlotlyChart'))

export const STRUCTURE_LABEL: Record<string, string> = {
  iron_condor: 'Iron condor', iron_butterfly: 'Iron butterfly', put_credit_spread: 'Put credit spread',
  call_credit_spread: 'Call credit spread', short_strangle: 'Short strangle', short_straddle: 'Short straddle', multi: 'Multi-structure',
  credit_spread: 'Credit spread', aggregate: 'All strategies', index: 'Index', other: 'Other',
}
const ok = (status: string | null | undefined) => status === 'OK'
const pctOrNull = (v: Num | undefined) => (v === null || v === undefined ? '—' : pct(v))

/** A figure greyed and starred when its data status is not "OK" (hover gives the status). */
export function Fig({v, kind = 'pct', status, indicative, digits = 2, currency = 'INR'}: {
  v: Num | undefined; kind?: 'pct' | 'pp' | 'num' | 'money'; status?: string | null; indicative?: boolean; digits?: number; currency?: string
}) {
  const weak = Boolean(indicative) || (status !== undefined && status !== null && !ok(status))
  const text = kind === 'pp' ? pp(v) : kind === 'num' ? num(v, digits) : kind === 'money' ? money(v, currency) : pct(v, digits)
  return <td className={`sc-mono ${weak ? 'sc-grey' : kind === 'num' ? '' : tone(v)}`} title={weak ? `${status ?? 'Indicative'}: indicative only` : status ?? undefined}>
    {text}{weak && v !== null && v !== undefined && <sup>*</sup>}</td>
}

export const HELP = {
  calmar: 'CAGR ÷ |maximum drawdown| (Scorecard). Above 2 healthy, 1 to 2 look closer, below 1 red flag.',
  mdd: 'Largest fall of the NAV from a peak (Scorecard, daily NAV).',
  sharpe: 'Mean daily return above the risk-free rate ÷ its standard deviation × √252 (Scorecard).',
  cvar: 'Average of the worst 5% of weekly returns (Scorecard).',
  indexCagr: 'CAGR of the passive NIFTY weekly index of the same structure over the strategy\'s own dates.',
  excessCagr: 'Strategy CAGR − passive index CAGR over the same dates.',
  thetarules: 'ThetaRules\' published NIFTY backtest of the same structure (CAGR since 2020, after charges), refreshed daily.',
  gap: 'Strategy CAGR − peer CAGR.',
  ytd: 'Calendar year to date. Ours: from the last NAV of last year (or from the start, marked partial).',
  perLot: 'Rupees per lot per year: Quantsapp publishes rupee P&L for one lot, so it is compared per lot and year, never as a %.',
  crisil: 'Strategy CAGR − CRISIL AIF Cat III index (10 years, all Category III funds).',
}

// ------------------------------------------------------------------------------------------- overview columns
export const GROUPS = {risk: 'Risk', index: 'vs passive index', peers: 'vs peers'} as const
export type Group = keyof typeof GROUPS

export function GroupHeads({show}: {show: Record<Group, boolean>}) {
  return <>
    {show.risk && <th colSpan={4} className="bm-group bm-new">Risk</th>}
    {show.index && <th colSpan={2} className="bm-group bm-new">vs passive index</th>}
    {show.peers && <th colSpan={7} className="bm-group bm-new">vs peers (refreshed daily)</th>}
  </>
}

export function GroupSubHeads({show}: {show: Record<Group, boolean>}) {
  return <>
    {show.risk && <><th title={HELP.calmar}>Calmar</th><th title={HELP.mdd}>Max DD</th><th title={HELP.sharpe}>Sharpe</th><th title={HELP.cvar}>CVaR 95% wk</th></>}
    {show.index && <><th title={HELP.indexCagr}>Index CAGR</th><th title={HELP.excessCagr}>Excess CAGR</th></>}
    {show.peers && <><th title={HELP.thetarules}>ThetaRules (same type)</th><th title={HELP.gap}>Gap</th><th title={HELP.ytd}>YTD ours</th>
      <th title={HELP.ytd}>YTD ThetaRules</th><th title={HELP.perLot}>₹/lot/yr ours</th><th title={HELP.perLot}>₹/lot/yr Quantsapp</th>
      <th title={HELP.crisil}>Gap vs CRISIL Cat III</th></>}
  </>
}

export const groupWidth = (show: Record<Group, boolean>) => (show.risk ? 4 : 0) + (show.index ? 2 : 0) + (show.peers ? 7 : 0)

export function GroupCells({rep, show}: {rep: Report; show: Record<Group, boolean>}) {
  const k = rep.risk
  const vi = rep.vs_index
  const vp = rep.vs_peers
  const tr = vp?.thetarules
  const qs = vp?.quantsapp
  const peerWeak = vp?.indicative_only
  return <>
    {show.risk && <><Fig v={k?.calmar.value} kind="num" status={k?.calmar.status} /><Fig v={k?.max_drawdown.value} status={k?.max_drawdown.status} />
      <Fig v={k?.sharpe.value} kind="num" status={k?.sharpe.status} /><Fig v={k?.cvar_95_weekly.value} status={k?.cvar_95_weekly.status} /></>}
    {show.index && <><Fig v={vi?.index_cagr} status={vi?.cagr_status} indicative={vi?.indicative_only} />
      <Fig v={vi?.excess_cagr} kind="pp" indicative={vi?.indicative_only || peerWeak} status={vi?.cagr_status} /></>}
    {show.peers && <>
      <td className="sc-mono" title={tr ? `${tr.name}${tr.stale ? ' · STALE' : ''}` : 'No ThetaRules row for this structure'}>{pctOrNull(tr?.cagr)}{tr?.stale && <sup>stale</sup>}</td>
      <Fig v={tr?.cagr_gap} kind="pp" indicative={peerWeak} status={vp?.cagr_status} />
      <Fig v={tr?.ours_ytd ?? vp?.ours?.ytd} status={tr?.ours_ytd_partial ? 'Partial year (started this year)' : undefined} />
      <td className={`sc-mono ${tone(tr?.ytd)}`}>{pctOrNull(tr?.ytd)}</td>
      <td className={`sc-mono ${tone(qs?.ours_per_lot_year)}`} title={qs && qs.ours_per_lot_year === null ? 'Lots per position unknown' : undefined}>{money(qs?.ours_per_lot_year)}</td>
      <td className="sc-mono" title={qs ? `Median of ${qs.count} positional weekly backtests (${qs.basis}); best ${qs.best_name}: ${money(qs.best_per_lot_year)}` : undefined}>{money(qs?.median_per_lot_year)}</td>
      <Fig v={vp?.crisil_cat3?.gap} kind="pp" indicative={peerWeak} status={vp?.cagr_status} />
    </>}
  </>
}

// ------------------------------------------------------------------------------------------- detail sections
const RISK_ROWS: [keyof NonNullable<Report['risk']>, string, 'pct' | 'num' | 'days', string?][] = [
  ['cagr', 'CAGR (vs risk-free)', 'pct'], ['absolute_return', 'Absolute return', 'pct'],
  ['calmar', 'Calmar', 'num', HELP.calmar], ['max_drawdown', 'Maximum drawdown', 'pct', HELP.mdd],
  ['longest_underwater', 'Longest time under water', 'days'], ['sharpe', 'Sharpe', 'num', HELP.sharpe],
  ['sortino', 'Sortino', 'num'], ['volatility', 'Volatility (annual)', 'pct'], ['cvar_95_weekly', 'CVaR 95% (weekly)', 'pct', HELP.cvar],
]

export function RiskSection({r}: {r: Report}) {
  const k = r.risk
  if (!k) return null
  const c = k.capture
  return <section className="panel sc-section">
    <h3>Risk</h3>
    <div className="sc-scroll"><table className="sc-table bm-compare"><thead><tr><th>Measure</th><th>Value</th><th>Status</th><th>Rating</th></tr></thead>
      <tbody>{RISK_ROWS.map(([key, label, kind, help]) => {
        const m = k[key] as RiskMeasure | undefined
        if (!m) return null
        const v = kind === 'days' ? (m.value === null ? '—' : `${m.value} days`) : kind === 'num' ? num(m.value) : pct(m.value)
        return <tr key={key}><td title={help}>{label}</td><td className={`sc-mono ${ok(m.status) ? '' : 'sc-grey'}`}>{v}</td>
          <td className={ok(m.status) ? '' : 'sc-grey'}>{m.status ?? '—'}</td><td>{m.rating ?? '—'}</td></tr>
      })}
        <tr><td title="Mean strategy return ÷ mean NIFTY return over the complete weeks NIFTY rose">Up capture vs NIFTY</td>
          <td className="sc-mono">{num(c.up_capture)}</td><td className={ok(c.status) ? '' : 'sc-grey'}>{c.status} · {c.up_weeks} up weeks</td><td>—</td></tr>
        <tr><td title="The same over the weeks NIFTY fell: below 1 falls less than NIFTY">Down capture vs NIFTY</td>
          <td className="sc-mono">{num(c.down_capture)}</td><td className={ok(c.status) ? '' : 'sc-grey'}>{c.status} · {c.down_weeks} down weeks</td><td>—</td></tr>
        <tr><td>Winning weeks</td><td className="sc-mono">{pct(c.win_weeks, 1)}</td><td className={ok(c.status) ? '' : 'sc-grey'}>{c.weeks} complete weeks</td><td>—</td></tr>
      </tbody></table></div>
    <p className="sc-muted">The Scorecard's own measures for this strategy, with its data status and rating. Capture and winning weeks use the complete weekly rows ("OK" from 40 weeks).</p>
  </section>
}

export function VsIndexSection({r}: {r: Report}) {
  const v = r.vs_index
  if (!v) return null
  if (v.note) return <section className="panel sc-section"><h3>vs passive index</h3><p className="sc-muted">{v.note}.</p></section>
  const weak = v.indicative_only
  return <section className="panel sc-section">
    <h3>vs {v.index_label ?? 'passive index'}</h3>
    <div className="sc-kv">
      <span>Window <b>{v.index_start ?? '—'} → {v.index_end ?? '—'}</b></span>
      <span>Index return <b className={tone(v.index_return)}>{pct(v.index_return, 3)}</b></span>
      <span title={HELP.indexCagr}>Index CAGR <b className={weak ? 'sc-grey' : tone(v.index_cagr)}>{pct(v.index_cagr)}{weak && '*'}</b></span>
      <span>Index max drawdown <b>{pct(v.index_max_drawdown)}</b></span>
      <span title={HELP.excessCagr}>Excess CAGR <b className={weak ? 'sc-grey' : tone(v.excess_cagr)}>{pp(v.excess_cagr)}{weak && '*'}</b></span>
      <span>Alpha vs index (annual) <b className={ok(v.alpha_status) ? tone(v.alpha_annual) : 'sc-grey'}>{pct(v.alpha_annual)}{!ok(v.alpha_status) && '*'}</b></span>
      <span>Beta vs index <b>{num(v.beta, 3)}</b></span>
      <span>R² <b>{num(v.r_squared, 3)}</b></span>
      <span>Daily returns (n) <b>{v.n}</b></span>
    </div>
    <p className="sc-muted">What a mechanical NIFTY weekly {STRUCTURE_LABEL[r.structure ?? ''] ?? 'strategy'} earned on the same days (built from NSE's F&O bhavcopy, held to expiry, Zerodha charges and 40 bps slippage). A strategy that cannot beat its own passive index adds risk, not skill.
      {weak && ` * CAGR status: ${v.cagr_status}; alpha status: ${v.alpha_status}. Indicative only.`}</p>
  </section>
}

export function VsPeersSection({r}: {r: Report}) {
  const v = r.vs_peers
  if (!v) return null
  const weak = Boolean(v.indicative_only)
  const star = weak ? '*' : ''
  const tr = v.thetarules
  const qs = v.quantsapp
  const rows: [string, string, string, string?][] = []
  if (tr) {
    rows.push([`ThetaRules: ${tr.name}${tr.stale ? ' (STALE)' : ''}`, `CAGR ${pct(tr.cagr)} · max DD ${pct(tr.max_dd)} · Calmar ${num(tr.calmar)}`,
      `CAGR gap ${pp(tr.cagr_gap)}${star} · Calmar gap ${num(tr.calmar_gap)}${star}`, HELP.thetarules])
    rows.push(['This year vs ThetaRules', `ThetaRules YTD ${pct(tr.ytd)}`,
      `Ours ${pct(tr.ours_ytd)}${tr.ours_ytd_partial ? ' (partial year)' : ''} · gap ${pp(tr.ytd_gap)}`, HELP.ytd])
  }
  if (qs) rows.push([`Quantsapp (${qs.count} positional weekly backtests, ${qs.basis})${qs.stale ? ' STALE' : ''}`,
    `Median ${money(qs.median_per_lot_year)} · best ${money(qs.best_per_lot_year)} (${qs.best_name})`,
    qs.ours_per_lot_year === null ? 'Ours: lots per position unknown' : `Ours ${money(qs.ours_per_lot_year)} (${num(qs.ours_lots_per_position, 2)} lots) · gap ${money(qs.gap)}`, HELP.perLot])
  if (v.crisil_cat3) rows.push([`CRISIL AIF Cat III (10 years)${v.crisil_cat3.stale ? ' STALE' : ''}`, pct(v.crisil_cat3.cagr), `Gap ${pp(v.crisil_cat3.gap)}${star}`, HELP.crisil])
  if (v.live_peers) rows.push([`Live and paper peers (${v.live_peers.count})`, `Median CAGR ${pct(v.live_peers.median_cagr)}`, `Beats ${pct(v.live_peers.percentile, 0)} of them${star}`])
  if (v.published_backtests) rows.push([`Published backtests, same structure (${v.published_backtests.count})`, '', `Beats ${pct(v.published_backtests.percentile, 0)} of them${star}`])
  return <section className="panel sc-section">
    <h3>vs peers ({STRUCTURE_LABEL[r.structure ?? ''] ?? r.structure ?? 'structure unknown'})</h3>
    {!rows.length ? <p className="sc-muted">No peer of this structure{r.underlying ? ` on ${r.underlying}` : ''}.</p> :
      <div className="sc-scroll"><table className="sc-table bm-compare"><thead><tr><th>Peer</th><th>Their figure</th><th>Comparison</th></tr></thead>
        <tbody>{rows.map(([a, b, c, help]) => <tr key={a}><td title={help}>{a}</td><td className="sc-mono">{b}</td><td className="sc-mono">{c}</td></tr>)}</tbody></table></div>}
    <p className="sc-muted">Structure against structure (the RPS auto-selector meets the iron condor peers). ThetaRules and Quantsapp are third-party backtests with their own rules and capital: compared, never ranked with live P&L.
      {weak && ` * Our CAGR status is "${v.cagr_status}": a CAGR from a few months is not like for like with a multi-year figure. Indicative only.`}</p>
  </section>
}

// ------------------------------------------------------------------------------------------- benchmarks and peers view
const DATA_KIND_ORDER = ['live', 'paper', 'backtest', 'aggregate', 'index']

function RefreshLine({last}: {last: PeerRefresh | null | undefined}) {
  if (!last) return <span className="sc-muted">Peer figures not refreshed yet: the first daily refresh runs after 16:10 IST.</span>
  const cls = last.status === 'OK' ? '' : last.status === 'RUNNING' ? '' : 'sc-neg'
  return <span>Last peer refresh <b className={cls}>{last.status}</b> · {last.day} · {last.trigger}
    {last.failed.length > 0 && <> · failed: {last.failed.join(', ')}</>}
    {last.partial.length > 0 && <> · values refused: {last.partial.join(', ')}</>}
    {last.added.length > 0 && <> · added: {last.added.length}</>}
    {last.tri && (last.tri.error ? <> · NIFTY TRI fetch failed: {last.tri.error}</> : <> · NIFTY TRI {last.tri.note ?? `${last.tri.stored ?? 0} stored`}</>)}</span>
}

export function BenchmarksView({s}: {s: BenchmarkSummary}) {
  const queryClient = useQueryClient()
  const refresh = useMutation({mutationFn: () => post('benchmark/peers/refresh/', {}),
    onSuccess: () => setTimeout(() => void queryClient.invalidateQueries({queryKey: ['scorecard']}), 30_000)})
  const [kinds, setKinds] = useState<string[]>(DATA_KIND_ORDER)
  const [showDisabled] = useState(false)
  const b = s.benchmarks
  const peers = (s.peers ?? []).filter((p) => (showDisabled || p.enabled) && kinds.includes(p.data_kind))
  if (!b) return <div className="sc-note sc-note-amber">This backend does not serve benchmarks beyond NIFTY yet.</div>
  return <>
    <section className="panel sc-section">
      <div className="sc-row"><h3>Benchmarks and peers</h3>
        <button className="button-secondary bm-small" disabled={refresh.isPending} onClick={() => refresh.mutate()}>{refresh.isPending ? 'Queued…' : 'Refresh peers now'}</button>
        <Downloads s={s} /></div>
      <div className="sc-kv"><RefreshLine last={s.peer_refresh} /></div>
      {refresh.isSuccess && <div className="sc-note">Refresh queued in the scorecard worker (about a minute: one page every 2 seconds).</div>}
      {refresh.error && <div className="sc-note sc-note-red">{(refresh.error as Error).message}</div>}
      {s.context && <p className="sc-muted">Context: {s.context.note} <a href={s.context.source_url} target="_blank" rel="noreferrer">SEBI study</a></p>}
    </section>
    <RiskReturnChart s={s} />
    <section className="panel sc-section">
      <h3>NIFTY 50 and passive NIFTY weekly indices</h3>
      <div className="sc-scroll"><table className="sc-table"><thead><tr><th>Benchmark</th><th>Kind</th><th>From</th><th>To</th><th>Days</th>
        <th>CAGR</th><th>Max DD</th><th>Calmar</th><th>Sharpe</th><th>Status</th><th>Capital / lot</th><th>Positions</th></tr></thead>
        <tbody>
          {(b.market ?? []).map((m) => <tr key={m.key}><td title={m.note}><b>{m.label}</b><div className="sc-sub">{m.closes} closes stored</div></td><td>market index</td>
            <td className="sc-mono">{m.start ?? '—'}</td><td className="sc-mono">{m.end ?? '—'}</td><td className="sc-mono">{m.days}</td>
            <Fig v={m.cagr} indicative={m.indicative_only} status={m.status} /><td className="sc-mono">{pct(m.max_drawdown)}</td>
            <td className="sc-mono">{num(m.calmar)}</td><td className="sc-mono">{num(m.sharpe)}</td><td className={ok(m.status) ? '' : 'sc-grey'}>{m.status}</td><td>—</td><td>—</td></tr>)}
          {b.indices.map((x) => <tr key={x.key}><td title={x.rule ? JSON.stringify(x.rule) : undefined}><b>{x.label}</b>
            {x.rule && <div className="sc-sub">{x.key === 'mix' ? 'equal weight of the four defined-risk indices' : `shorts ${pct(Number(x.rule.short_otm_pct ?? 0), 1)} OTM${Number(x.rule.wing_pts) ? `, ${x.rule.wing_pts}-pt wings` : ', unhedged'}`}</div>}</td>
            <td>passive strategy index</td><td className="sc-mono">{x.start ?? '—'}</td><td className="sc-mono">{x.end ?? '—'}</td><td className="sc-mono">{x.days}</td>
            <Fig v={x.cagr} indicative={x.indicative_only} status={x.status} /><td className="sc-mono">{pct(x.max_drawdown)}</td>
            <td className="sc-mono">{num(x.calmar)}</td><td className="sc-mono">{num(x.sharpe)}</td><td className={ok(x.status) ? '' : 'sc-grey'}>{x.status}</td>
            <td className="sc-mono">{money(x.capital)}</td><td className="sc-mono">{x.positions}</td></tr>)}
        </tbody></table></div>
      <p className="sc-muted">Bhavcopy {b.chain.first ?? '—'} → {b.chain.last ?? '—'}: {b.chain.days_ok} days stored, {b.chain.days_missing} missing, {b.chain.days_not_yet} not yet published ({b.chain.source}; last fetched {b.chain.last_fetched?.slice(0, 16).replace('T', ' ') ?? '—'}). Costs: {b.costs}. The headline NIFTY figures and alpha use the price index; the TRI includes dividends.</p>
    </section>
    <IndexPositions keys={b.indices.filter((x) => x.key !== 'mix').map((x) => [x.key, x.label] as [string, string])} />
    <section className="panel sc-section">
      <div className="sc-row"><h3>Peers</h3>
        <div className="sc-segment" role="group" aria-label="Data kind">{DATA_KIND_ORDER.map((k) =>
          <button key={k} className={kinds.includes(k) ? 'active' : ''} onClick={() => setKinds(kinds.includes(k) ? kinds.filter((x) => x !== k) : [...kinds, k])}>{k}</button>)}</div></div>
      <PeerTable peers={peers} />
      <p className="sc-muted">ThetaRules, Quantsapp and CRISIL are re-read from their pages once a day after 16:10 IST; a row whose last read failed, or that was not read for 3 days, is STALE. A peer with its own series is scored with the Scorecard formulas ("recomputed from series"). Backtests are compared structure with structure and never ranked against live results.</p>
    </section>
  </>
}

export function PeerTable({peers}: {peers: Peer[]}) {
  if (!peers.length) return <p className="sc-muted">No peers match.</p>
  return <div className="sc-scroll"><table className="sc-table"><thead><tr><th>Peer</th><th>Structure</th><th>Data</th><th>Verification</th>
    <th>CAGR</th><th>Max DD</th><th>Calmar</th><th>Sharpe</th><th>Alpha / beta</th><th>YTD</th><th>Worst year</th><th title={HELP.perLot}>₹/lot/yr</th>
    <th>Trades · win · PF</th><th>Period</th><th>As of</th><th>Last read</th><th>Metrics</th></tr></thead>
    <tbody>{peers.map((p) => <tr key={p.peer_id} className={p.enabled ? '' : 'sc-grey'}>
      <td><b>{p.source_url ? <a href={p.source_url} target="_blank" rel="noreferrer">{p.name}</a> : p.name}</b>
        <div className="sc-sub">{p.provider} · {p.kind}{p.stale && <b className="sc-neg"> · STALE</b>}</div></td>
      <td>{STRUCTURE_LABEL[p.structure] ?? p.structure}<div className="sc-sub">{p.underlying}</div></td>
      <td>{p.data_kind}<div className="sc-sub">{[p.holding, p.expiry_cycle].filter(Boolean).join(' · ')}</div></td><td className="sc-sub">{p.verification}</td>
      <td className={`sc-mono ${tone(p.cagr)}`}>{pct(p.cagr)}</td><td className="sc-mono">{pct(p.max_dd)}</td><td className="sc-mono">{num(p.calmar_calc ?? p.calmar)}</td>
      <td className="sc-mono">{num(p.sharpe)}</td><td className="sc-mono">{p.alpha_annual === null && p.beta === null ? '—' : `${pct(p.alpha_annual)} / ${num(p.beta)}`}</td>
      <td className={`sc-mono ${tone(p.ytd_return)}`} title={p.yearly_returns ? Object.entries(p.yearly_returns).map(([y, v]) => `${y}: ${pct(v)}`).join(' · ') : undefined}>
        {pct(p.ytd_return)}{p.ytd_year ? <span className="sc-sub"> {p.ytd_year}</span> : null}</td>
      <td className={`sc-mono ${tone(p.worst_year)}`}>{pct(p.worst_year)}</td>
      <td className={`sc-mono ${tone(p.pnl_inr_per_lot_year)}`} title={p.pnl_basis ?? undefined}>{money(p.pnl_inr_per_lot_year)}{p.pnl_basis === 'before costs' && <sup>bc</sup>}</td>
      <td className="sc-mono">{p.trades ?? '—'} · {pct(p.win_rate, 0)} · {num(p.profit_factor)}</td>
      <td className="sc-mono">{p.series_start ? `${p.series_start} → ${p.series_end}` : `${p.period_start ?? '—'} → ${p.period_end ?? '—'}`}</td>
      <td className="sc-mono">{p.as_of ?? '—'}</td>
      <td className="sc-mono" title={p.scrape_status || undefined}>{p.checked_on ?? '—'}<div className={`sc-sub ${String(p.scrape_status).startsWith('failed') ? 'sc-neg' : ''}`}>{p.fetch ?? 'manual'}{p.scrape_status ? ` · ${p.scrape_status.slice(0, 40)}` : ''}</div></td>
      <td className="sc-sub">{p.metrics_source ?? 'as reported'}</td>
    </tr>)}</tbody></table></div>
}

function Downloads({s}: {s: BenchmarkSummary}) {
  const stamp = s.as_of ?? 'latest'
  const strategies = () => download(`weekly_cagr_benchmarks_strategies_${stamp}.csv`,
    toCsv(s.rows.map((r) => flatten({legacy_id: r.instance_key, name: r.name, kind: r.kind, mode: r.mode, ...(r.report ?? {})} as Record<string, unknown>))))
  const bench = () => download(`weekly_cagr_benchmarks_peers_${stamp}.csv`,
    toCsv([...(s.benchmarks?.market ?? []), ...(s.benchmarks?.indices ?? []), ...(s.peers ?? [])].map((x) => flatten(x as unknown as Record<string, unknown>))))
  const json = () => download(`weekly_cagr_benchmarks_${stamp}.json`, JSON.stringify(s, null, 2), 'application/json')
  return <span className="sc-row bm-downloads">
    <button className="button-secondary bm-small" onClick={strategies}>Strategies CSV</button>
    <button className="button-secondary bm-small" onClick={bench}>Benchmarks and peers CSV</button>
    <button className="button-secondary bm-small" onClick={json}>JSON</button>
  </span>
}

function IndexPositions({keys}: {keys: [string, string][]}) {
  const [key, setKey] = useState('')
  const q = useQuery({...benchmarkQueries.indexTrades(key), enabled: Boolean(key)})
  const trades = q.data?.trades ?? []
  const legs = (t: IndexTrade) => Array.isArray(t.legs)
    ? (t.legs as [string, number, number][]).map(([right, k, lots]) => `${lots < 0 ? 'S' : 'L'} ${k}${right === 'C' || right === 'CE' ? 'CE' : right === 'P' || right === 'PE' ? 'PE' : right}`).join('; ')
    : String(t.legs)
  return <section className="panel sc-section">
    <div className="sc-row"><h3>Passive index positions</h3>
      <select aria-label="Passive index" value={key} onChange={(e) => setKey(e.target.value)}>
        <option value="">Choose an index to audit</option>{keys.map(([k, l]) => <option key={k} value={k}>{l}</option>)}</select>
      {key && trades.length > 0 && <button className="button-secondary bm-small" onClick={() => download(`strategy_index_trades_${key}.csv`,
        toCsv(trades.map((t) => ({...t, legs: legs(t)}) as unknown as Record<string, unknown>)))}>Positions CSV</button>}</div>
    {key && q.isLoading && <Skeleton lines={4} height={160} />}
    {key && trades.length > 0 && <div className="sc-scroll bm-positions"><table className="sc-table"><thead><tr><th>Opened</th><th>Expiry</th><th>Legs</th><th>Lot</th>
      <th>Spot open</th><th>Spot expiry</th><th>Credit</th><th>Charges</th><th>Net P&L</th><th>Settled from</th><th>Status</th></tr></thead>
      <tbody>{[...trades].reverse().map((t) => <tr key={`${t.opened}-${t.expiry}`}>
        <td className="sc-mono">{t.opened}</td><td className="sc-mono">{t.expiry}</td><td className="sc-mono">{legs(t)}</td><td className="sc-mono">{t.lot_size}</td>
        <td className="sc-mono">{num(t.spot_open)}</td><td className="sc-mono">{num(t.spot_expiry)}</td><td className="sc-mono">{money(t.credit)}</td>
        <td className="sc-mono">{money(t.charges)}</td><td className={`sc-mono ${tone(t.net_pnl)}`}>{money(t.net_pnl)}</td><td className="sc-sub">{t.settle_source}</td><td>{t.status}</td></tr>)}</tbody></table></div>}
    {key && !q.isLoading && !trades.length && <p className="sc-muted">No positions stored for this index yet.</p>}
    <p className="sc-muted">Every position of the passive index (one lot, opened at an expiry close into the next expiry, held to expiry), so the yardstick can be audited.</p>
  </section>
}

// ------------------------------------------------------------------------------------------- risk / return chart
export function RiskReturnChart({s}: {s: BenchmarkSummary}) {
  const pts = useMemo(() => {
    const out: {name: string; cagr: number; dd: number | null; group: string; weak: boolean}[] = []
    for (const r of s.rows) {
      const c = r.report?.since_inception?.cagr
      if (r.report?.status === 'OK' && c !== null && c !== undefined)
        out.push({name: r.name, cagr: c, dd: r.report.risk?.max_drawdown.value ?? null, group: 'Strategies', weak: Boolean(r.report.since_inception?.indicative_only)})
    }
    for (const m of [...(s.benchmarks?.market ?? []), ...(s.benchmarks?.indices ?? [])])
      if (m.cagr !== null) out.push({name: m.label, cagr: m.cagr, dd: m.max_drawdown, group: 'Indices', weak: m.indicative_only})
    for (const p of s.peers ?? [])
      if (p.enabled && p.cagr !== null) out.push({name: p.name, cagr: p.cagr, dd: p.max_dd, group: 'Peers', weak: p.stale})
    return out
  }, [s])
  if (!pts.length) return null
  const rf = s.risk_free?.INR
  const xmax = Math.max(30, ...pts.map((p) => Math.abs(p.dd ?? 0) * 100 + 2))
  const groups: [string, string][] = [['Strategies', '#257de0'], ['Indices', '#6b7280'], ['Peers', '#e8590c']]
  const data: Record<string, unknown>[] = groups.map(([g, color]) => {
    const ps = pts.filter((p) => p.group === g)
    return {x: ps.map((p) => (p.dd === null ? 0.4 : Math.abs(p.dd) * 100)), y: ps.map((p) => p.cagr * 100), type: 'scatter', mode: 'markers', name: g,
      text: ps.map((p) => `${p.name}${p.dd === null ? ' (no drawdown reported)' : ''}${p.weak ? ' · indicative / stale' : ''}`),
      hovertemplate: '%{text}<br>CAGR %{y:.1f}% · max DD %{x:.1f}%<extra></extra>',
      marker: {color, size: 9, line: {color: '#fff', width: 1}, opacity: ps.map((p) => (p.weak ? 0.45 : 1))}}
  })
  for (const c of [1, 2]) data.push({x: [0, xmax], y: [0, c * xmax], type: 'scatter', mode: 'lines', name: `Calmar ${c}`, line: {dash: 'dot', color: '#bbb', width: 1}, hoverinfo: 'skip'})
  if (rf !== undefined) data.push({x: [0, xmax], y: [rf * 100, rf * 100], type: 'scatter', mode: 'lines', name: 'Risk-free', line: {color: '#999', width: 1}, hoverinfo: 'skip'})
  return <section className="panel sc-chart"><Suspense fallback={<Skeleton lines={4} height={340} />}>
    <PlotlyChart style={{height: 340}} data={data}
      layout={{title: {text: 'Risk vs return: strategies, indices and peers (CAGR against maximum drawdown)'}, margin: {l: 60, r: 20, t: 40, b: 44},
        xaxis: {title: {text: 'Max drawdown, %'}, range: [0, xmax]}, yaxis: {title: {text: 'CAGR, %'}}}} />
  </Suspense><p className="sc-muted">Above the Calmar 2 line: return at least twice the worst fall. Faded points are indicative (short history) or stale. A strategy's CAGR from a few months is not like for like with multi-year figures.</p></section>
}

// ------------------------------------------------------------------------------------------- admin
const PEER_FIELDS: [keyof Peer, string, 'number' | 'text' | 'date'][] = [
  ['name', 'Name', 'text'], ['provider', 'Provider', 'text'], ['structure', 'Structure', 'text'], ['underlying', 'Underlying', 'text'],
  ['data_kind', 'Data kind (live / paper / backtest / aggregate / index)', 'text'], ['verification', 'Verification', 'text'],
  ['cagr', 'CAGR (fraction)', 'number'], ['max_dd', 'Max drawdown (fraction, ≤ 0)', 'number'], ['sharpe', 'Sharpe', 'number'],
  ['calmar', 'Calmar', 'number'], ['ytd_return', 'YTD return (fraction)', 'number'], ['ytd_year', 'YTD year', 'number'],
  ['pnl_inr', 'P&L ₹ (before costs)', 'number'], ['pnl_inr_after_costs', 'P&L ₹ after costs', 'number'], ['lots', 'Lots', 'number'],
  ['period_start', 'Period start', 'date'], ['period_end', 'Period end', 'date'], ['as_of', 'As of', 'date'], ['checked_on', 'Checked on', 'date'],
  ['review_days', 'Review every (days)', 'number'], ['source_url', 'Source URL', 'text'],
  ['fetch', 'Fetch (manual / scrape / csv_url / json_url)', 'text'], ['fetch_url', 'Feed URL (https)', 'text'], ['notes', 'Notes', 'text'],
]

async function readFile(f: File | undefined | null): Promise<string> {
  return f ? await f.text() : ''
}

export function BenchmarkAdmin({peers}: {peers: Peer[]}) {
  const queryClient = useQueryClient()
  const all = useQuery(benchmarkQueries.peers())
  const list = all.data?.peers ?? peers
  const [pid, setPid] = useState('')
  const [form, setForm] = useState<Record<string, string>>({})
  const [newId, setNewId] = useState('')
  const [series, setSeries] = useState({peer_id: '', csv: ''})
  const [tri, setTri] = useState('')
  const act = useMutation({mutationFn: ({path, body}: {path: string; body: Record<string, unknown>}) => post(path, body),
    onSuccess: () => void queryClient.invalidateQueries({queryKey: ['scorecard']})})
  const current = list.find((p) => p.peer_id === pid)
  const pick = (id: string) => {
    setPid(id)
    const p = list.find((x) => x.peer_id === id)
    setForm(p ? Object.fromEntries(PEER_FIELDS.map(([k]) => [k, p[k] === null || p[k] === undefined ? '' : String(p[k])])) : {})
  }
  const changes = (): Record<string, unknown> => {
    const out: Record<string, unknown> = {peer_id: pid || newId.trim()}
    for (const [k, , type] of PEER_FIELDS) {
      const was = current ? (current[k] === null || current[k] === undefined ? '' : String(current[k])) : ''
      const v = form[k] ?? ''
      if (v === was) continue
      out[k] = v === '' ? null : type === 'number' ? Number(v) : v
    }
    return out
  }
  return <div className="sc-admin">
    <section className="panel sc-section">
      <h3>Peers</h3>
      <p className="sc-muted">Scraped rows are overwritten by the next daily refresh; set Fetch to "manual" to keep your own figures. Fractions: 0.85, not 85.</p>
      <div className="sc-row">
        <select aria-label="Peer" value={pid} onChange={(e) => pick(e.target.value)}>
          <option value="">New peer…</option>{list.map((p) => <option key={p.peer_id} value={p.peer_id}>{p.name} ({p.peer_id}){p.enabled ? '' : ' · disabled'}</option>)}</select>
        {!pid && <input aria-label="New peer id" placeholder="peer_id (new)" value={newId} onChange={(e) => setNewId(e.target.value)} />}
        {current && <button className="button-secondary bm-small" disabled={act.isPending}
          onClick={() => act.mutate({path: 'benchmark/peers/', body: {peer_id: pid, enabled: !current.enabled}})}>{current.enabled ? 'Disable' : 'Enable'}</button>}
      </div>
      <div className="bm-form">{PEER_FIELDS.map(([k, label, type]) =>
        <label key={k}>{label}<input aria-label={label} type={type} step="any" value={form[k] ?? ''} onChange={(e) => setForm({...form, [k]: e.target.value})} /></label>)}</div>
      <div className="sc-row"><button className="button-primary" disabled={act.isPending || !(pid || newId.trim())}
        onClick={() => act.mutate({path: 'benchmark/peers/', body: changes()})}>Save peer</button>
        <button className="button-secondary" disabled={act.isPending} onClick={() => act.mutate({path: 'benchmark/peers/refresh/', body: {}})}>Refresh peers now</button></div>
    </section>
    <section className="panel sc-section">
      <h3>Peer series (weekly or daily NAV or returns)</h3>
      <p className="sc-muted">CSV with a <code>date</code> column and <code>nav</code> (any level) or <code>ret</code> (decimals: 0.012 = 1.2%). Replaces the stored series; CAGR, drawdown, Calmar, Sharpe, alpha and beta are then recomputed with the Scorecard formulas.</p>
      <div className="sc-row">
        <select aria-label="Series peer" value={series.peer_id} onChange={(e) => setSeries({...series, peer_id: e.target.value})}>
          <option value="">Choose a peer</option>{list.map((p) => <option key={p.peer_id} value={p.peer_id}>{p.name}</option>)}</select>
        <input aria-label="Series file" type="file" accept=".csv,text/csv" onChange={async (e) => setSeries({...series, csv: await readFile(e.target.files?.[0])})} />
        <button className="button-secondary" disabled={!series.peer_id || !series.csv || act.isPending}
          onClick={() => act.mutate({path: 'benchmark/peers/series/', body: series})}>Import series</button></div>
    </section>
    <section className="panel sc-section">
      <h3>NIFTY 50 TRI and passive indices</h3>
      <p className="sc-muted">Import the TRI from niftyindices.com's export. The daily refresh fetches it itself only once its TRI fetch is turned on in the settings (peer_refresh.tri_fetch); until then, or if a fetch fails, import the site's export (Reports → Historical Data → Total returns Index Values, NIFTY 50, csv); a value not above the price index is refused.</p>
      <div className="sc-row">
        <input aria-label="TRI file" type="file" accept=".csv,text/csv" onChange={async (e) => setTri(await readFile(e.target.files?.[0]))} />
        <button className="button-secondary" disabled={!tri || act.isPending} onClick={() => act.mutate({path: 'benchmark/tri/', body: {csv: tri}})}>Import TRI</button>
        <button className="button-secondary" disabled={act.isPending} onClick={() => act.mutate({path: 'benchmark/indices/sync/', body: {}})}>Fetch bhavcopy and rebuild indices</button></div>
    </section>
    {act.error && <div className="sc-note sc-note-red">{(act.error as Error).message}</div>}
    {act.isSuccess && <div className="sc-note">Saved: {JSON.stringify(act.data).slice(0, 200)}</div>}
  </div>
}
