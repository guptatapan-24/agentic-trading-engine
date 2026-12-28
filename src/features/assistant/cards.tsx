/* eslint-disable @typescript-eslint/no-explicit-any -- each card reads the shape of its own lookup */
import {AlertTriangle, ArrowUpRight, CheckCircle2, CircleDashed, CircleSlash, Play, XCircle} from 'lucide-react'
import {useMutation, useQueryClient} from '@tanstack/react-query'
import {type ReactNode, useState} from 'react'
import {Link} from 'react-router-dom'
import {RangeBar, wholeMoney} from '../insights/parts'
import {pctValue, signedMoney, toneOf} from '../intelligence/format'
import {formatIst, formatIstDay} from '../intelligence/time'
import {decideAction} from '../agents/queries'
import type {Card} from './api'
import {useAssistant} from './store'

const whole = (value: number) => value.toLocaleString('en-IN', {maximumFractionDigits: 0})
const money = (value: unknown, currency = 'INR') => <b className={toneOf(value)}>{signedMoney(value, currency)}</b>
const when = (iso?: string | null) => (iso ? formatIst(iso) : '—')
const day = (iso?: string | null) => (iso ? formatIstDay(String(iso).slice(0, 10)) : '—')

function Light({ok, label}: {ok: boolean | null; label: string}) {
  return <span className={`as-light ${ok === null ? 'as-light-unknown' : ok ? 'as-light-ok' : 'as-light-bad'}`}><i aria-hidden="true" />{label}</span>
}

function Rows({children}: {children: ReactNode}) {
  return <ul className="as-rows">{children}</ul>
}

function Status({card}: {card: Card}) {
  const d = card.data
  if (card.lookup === 'broker') {
    if (!d.connections?.length) return <p className="as-muted">No broker connection is set up.</p>
    return <Rows>{d.connections.map((c: any, i: number) => <li key={i}><Light ok={c.ready} label={`${c.broker} (${c.mode})`} /><span>{c.status}</span></li>)}</Rows>
  }
  if (card.lookup === 'system') {
    return <>
      <Light ok={d.ready} label={d.ready ? 'Ready to trade' : 'Not ready to trade'} />
      {d.problems?.length > 0 && <Rows>{d.problems.map((p: any, i: number) => <li key={i}><span className="as-strong">{p.area}</span><span>{p.message}</span></li>)}</Rows>}
    </>
  }
  return <><Light ok={d.state === 'READY' || d.state === 'OK' ? true : d.state ? false : null} label={d.message || d.state || 'Unknown'} />
    {d.latest_session && <p className="as-muted">Latest day loaded: {day(d.latest_session)}</p>}</>
}

function Strategies({card}: {card: Card}) {
  return <Rows>{(card.data.strategies ?? []).slice(0, 8).map((s: any) => <li key={s.id}>
    <Link to={s.link} className="as-strong">{s.name}</Link>
    <span className={s.trouble ? 'negative-text' : s.on ? '' : 'as-muted'}>{s.on ? s.state : 'Switched off'}</span>
  </li>)}</Rows>
}

function Positions({card}: {card: Card}) {
  const trades = card.data.trades ?? []
  if (!trades.length) return <p className="as-muted">No open trades.</p>
  return <Rows>{trades.slice(0, 6).map((t: any) => <li key={t.trade} className="as-position">
    <div><Link to={t.link} className="as-strong">{t.strategy}</Link><small>{t.instrument} · {t.mode}{t.days_to_expiry !== null ? ` · ${t.days_to_expiry} days to expiry` : ''}</small></div>
    <div className="as-right">{t.result_now === null ? <span className="as-muted">No price yet</span> : money(t.result_now, t.currency)}
      <small>{t.measured_at ? `as of ${when(t.measured_at)}` : 'prices unavailable'}</small></div>
    {t.pct_of_max_loss !== null && t.pct_of_max_loss !== undefined && <div className="as-meter" role="meter" aria-valuemin={0} aria-valuemax={100}
      aria-valuenow={Math.max(0, Math.min(100, t.pct_of_max_loss))} aria-label={`${pctValue(t.pct_of_max_loss, false, 1)} of the largest possible loss used`}>
      <span style={{width: `${Math.max(0, Math.min(100, t.pct_of_max_loss))}%`}} /><small>{pctValue(t.pct_of_max_loss, false, 1)} of the largest loss used</small></div>}
    {(t.warnings ?? []).map((w: string, i: number) => <p key={i} className="as-warn"><AlertTriangle aria-hidden="true" />{w}</p>)}
  </li>)}</Rows>
}

function Trades({card}: {card: Card}) {
  const d = card.data
  return <>
    {(d.totals ?? []).map((t: any) => <div className="as-stats" key={`${t.mode}${t.currency}`}>
      <span><small>{t.mode} trades</small><b>{t.trades}</b></span>
      <span><small>Won</small><b>{t.win_rate_pct === null ? '—' : `${t.win_rate_pct}%`}</b></span>
      <span><small>Net ({t.currency})</small>{money(t.net, t.currency)}</span>
    </div>)}
    {!d.matching && <p className="as-muted">No finished trades match.</p>}
    <Rows>{(d.newest ?? []).slice(0, 5).map((t: any) => <li key={t.trade}>
      <Link to={t.link}>{day(t.closed || t.opened)} · {t.instance}</Link>{money(t.net, t.currency)}
    </li>)}</Rows>
  </>
}

function Trade({card}: {card: Card}) {
  const d = card.data
  return <>
    <div className="as-stats"><span><small>Result</small>{money(d.net, d.currency)}</span><span><small>Closed</small><b>{day(d.closed)}</b></span><span><small>Exit</small><b>{d.exit || '—'}</b></span></div>
    {d.story?.headline && <p>{d.story.headline}</p>}
    {d.review?.summary && <p className="as-muted">{d.review.summary}</p>}
  </>
}

function Orders({card}: {card: Card}) {
  const d = card.data
  return <>
    <div className="as-chips">{Object.entries(d.by_status ?? {}).map(([status, n]) => <span key={status} className="as-chip">{status.toLowerCase().replace(/_/g, ' ')} {String(n)}</span>)}</div>
    {!d.total && <p className="as-muted">No orders on this day.</p>}
    <Rows>{(d.newest ?? []).slice(0, 5).map((o: any, i: number) => <li key={i}><span>{when(o.time)} · {o.side} {o.instrument}</span><span className={o.reason ? 'negative-text' : ''}>{o.reason || o.status.toLowerCase()}</span></li>)}</Rows>
  </>
}

const STEP_ICON = {OK: CheckCircle2, STOP: XCircle, UNKNOWN: CircleDashed, SKIPPED: CircleSlash} as const
function Path({card}: {card: Card}) {
  const d = card.data
  return <ol className="as-path">{(d.steps ?? []).map((s: any, i: number) => {
    const Icon = STEP_ICON[s.state as keyof typeof STEP_ICON] ?? CircleDashed
    return <li key={i} className={`as-step as-step-${String(s.state).toLowerCase()}`}><Icon aria-label={s.state} /><div><b>{s.step}</b><span>{s.text}</span></div></li>
  })}</ol>
}

function Market({card}: {card: Card}) {
  const d = card.data
  if (!d.available) return <p className="as-muted">No market history is stored yet.</p>
  return <>
    <div className="as-stats"><span><small>NIFTY close</small><b>{whole(d.close)}</b></span><span><small>Change</small><b className={toneOf(d.change_pct)}>{pctValue(d.change_pct, true)}</b></span>
      <span><small>Market</small><b>{d.type}</b></span></div>
    {d.sentence && <p>{d.sentence}</p>}
    {d.missing_sessions > 0 && <p className="as-warn"><AlertTriangle aria-hidden="true" />The last {d.missing_sessions} trading day(s) have not arrived yet.</p>}
  </>
}

function Range({card}: {card: Card}) {
  const d = card.data
  if (d.status !== 'RANGE') return <p className="as-muted">{d.needed ? `No amount yet: ${d.trades ?? d.days ?? 0} of the ${d.needed} needed.` : 'No range yet.'}</p>
  if (card.lookup === 'market_range') return <RangeBar label={card.title} low={d.low} middle={d.middle} high={d.high} mark={d.last_close} format={whole} />
  return <>
    <RangeBar label={card.title} low={d.low} middle={d.middle} high={d.high} zero format={(value) => wholeMoney(value, d.currency ?? 'INR')} />
    <p className="as-muted">{d.confidence ? `${d.confidence.toLowerCase()} confidence · ` : ''}{d.source === 'REPLAY' ? `from ${d.replay_trades} replayed trades` : `from ${d.trades} real trades`}, after charges</p>
  </>
}

function Fit({card}: {card: Card}) {
  const d = card.data
  return <>
    {d.clear_verdicts ? <Rows>{d.clear.slice(0, 6).map((r: any, i: number) => <li key={i}><span>{r.strategy_type} · {r.timeframe} · {r.market}</span>
      <span className={r.verdict === 'suits' ? 'positive-text' : 'negative-text'}>{r.verdict}</span></li>)}</Rows>
      : <p className="as-muted">Not sure yet for any strategy type: the replays do not show a clear difference.</p>}
  </>
}

function Ideas({card}: {card: Card}) {
  const ideas = card.data.ideas ?? []
  if (!ideas.length) return <p className="as-muted">No ideas yet. "Nothing to change" is a valid answer.</p>
  return <Rows>{ideas.slice(0, 3).map((idea: any) => <li key={idea.id} className="as-idea"><div><b>{idea.title}</b><small>{idea.why}</small></div>
    {idea.link && <Link className="as-link" to={idea.link}>Look<ArrowUpRight aria-hidden="true" /></Link>}</li>)}</Rows>
}

function Performance({card}: {card: Card}) {
  const d = card.data
  if (!d.available) return <p className="as-muted">The scorecard has no figures yet.</p>
  return <Rows>{d.strategies.slice(0, 6).map((s: any, i: number) => <li key={i}><span>{s.strategy} <small>({s.mode}{s.plain?.too_early ? ', too early to judge' : ''})</small></span>
    <span>{s.profit_since_start === null || s.profit_since_start === undefined ? '—' : money(s.profit_since_start, s.currency)}
      {s.plain?.return && <small> {s.plain.return}</small>}</span></li>)}</Rows>
}

function Backtests({card}: {card: Card}) {
  const runs = card.data.newest ?? []
  if (!runs.length) return <p className="as-muted">No saved backtests match.</p>
  return <Rows>{runs.map((r: any) => <li key={r.run}><Link to={r.link}>{r.strategy}: {day(r.from)} to {day(r.to)}</Link><span>{r.timeframe}</span></li>)}</Rows>
}

function Growth({points}: {points: {day: string; value: number}[]}) {
  if (points.length < 2) return null
  const values = points.map((p) => p.value)
  const low = Math.min(...values), high = Math.max(...values), span = high - low || 1
  const path = points.map((p, i) => `${(i / (points.length - 1)) * 100},${36 - ((p.value - low) / span) * 32}`).join(' ')
  return <svg className="as-growth" viewBox="0 0 100 40" preserveAspectRatio="none" role="img" aria-label={`Account value from ${whole(values[0])} to ${whole(values[values.length - 1])}`}>
    <polyline points={path} fill="none" vectorEffect="non-scaling-stroke" />
  </svg>
}

function Backtest({card}: {card: Card}) {
  const d = card.data
  if (d.status !== 'Done') return <p className="as-muted">This backtest is {String(d.status).toLowerCase()}{d.progress_pct ? ` (${d.progress_pct}%)` : ''}.</p>
  return <>
    <div className="as-stats">
      <span><small>Net result</small>{money(d.net, d.currency ?? 'INR')}</span>
      <span><small>Worst fall</small><b className="negative-text">{signedMoney(d.worst_fall, d.currency ?? 'INR')}</b></span>
      <span><small>Trades</small><b>{d.wins} won · {d.losses} lost</b></span>
    </div>
    <Growth points={d.growth ?? []} />
    {d.nifty_change_pct !== null && d.nifty_change_pct !== undefined && <p className="as-muted">NIFTY over the same days: {pctValue(d.nifty_change_pct, true)}</p>}
  </>
}

function Prepare({card}: {card: Card}) {
  const watch = useAssistant((state) => state.watch)
  const d = card.data
  return <div className="as-prepare">
    <p>{day(d.from)} to {day(d.to)}. You press Run on the Backtest tab; the Assistant never starts one.</p>
    <Link className="as-button" to={d.link} onClick={() => watch({strategy: d.strategy_id, since: new Date().toISOString(), label: d.strategy})}>
      <Play aria-hidden="true" />Open the Backtest tab</Link>
  </div>
}

function Events({card}: {card: Card}) {
  const items = card.data.events ?? []
  if (!items.length) return <p className="as-muted">No important events found.</p>
  return <Rows>{items.slice(0, 6).map((e: any, i: number) => <li key={i}><span>{typeof e === 'string' ? e : e.event || e.title}</span><span className="as-muted">{e.at ? when(e.at) : ''}</span></li>)}</Rows>
}

function Learning({card}: {card: Card}) {
  const d = card.data
  return <>
    <Light ok={d.unlocked} label={d.unlocked ? 'Unlocked' : 'Still learning, locked'} />
    <Rows>{(d.conditions ?? []).map((c: any) => <li key={c.key}><span>{c.label}</span><span className={c.passed ? 'positive-text' : 'as-muted'}>{c.need ? `${c.have} of ${c.need}` : c.passed ? 'passed' : 'not yet'}</span></li>)}</Rows>
  </>
}

function Changes({card}: {card: Card}) {
  const d = card.data
  const lines: [string, ReactNode][] = [
    ['Finished trades', d.finished_trades?.count ? (d.finished_trades.totals ?? []).map((t: any) => <span key={t.mode + t.currency}>{t.trades} {t.mode} {money(t.net, t.currency)} </span>) : 'None'],
    ['New trades', d.opened_trades?.length ? d.opened_trades.map((t: any) => t.strategy).join(', ') : 'None'],
    ['Setting changes', d.setting_changes?.length ? d.setting_changes.map((v: any) => `${v.strategy} (v${v.version})`).join(', ') : 'None'],
    ['Switched on or off', d.switches?.length ? d.switches.map((a: any) => `${a.strategy}: ${a.action}`).join(', ') : 'None'],
    ['Market', d.market ? (d.market.type_changed ? `${d.market.day_before?.type} → ${d.market.type}` : `${d.market.type}, unchanged`) : 'No data'],
    ['New ideas', d.new_ideas?.length ? d.new_ideas.join('; ') : 'None'],
  ]
  return <Rows>{lines.map(([label, value]) => <li key={label}><span className="as-muted">{label}</span><span>{value}</span></li>)}</Rows>
}

const agentName = (value: string) => String(value ?? '').replaceAll('_', ' ')

function Agents({card}: {card: Card}) {
  const rows = card.data.agents ?? []
  return <>
    <Rows>{rows.map((a: any) => <li key={a.agent}>
      <span className="as-strong">{a.title}</span>
      <span className={a.brake || a.status === 'ERROR' ? 'negative-text' : a.mode === 'OFF' ? 'as-muted' : ''}>
        {a.mode}{a.brake ? ' · braked' : ''}{a.waiting_for_approval ? ` · ${a.waiting_for_approval} to approve` : ''}
        {a.last_run ? ` · ran ${when(a.last_run)}` : ' · not run yet'}</span>
    </li>)}</Rows>
    {(card.data.recent_actions ?? []).length > 0 && <Rows>{card.data.recent_actions.slice(0, 5).map((a: any, i: number) => <li key={i}>
      <span>{agentName(a.agent)}: {agentName(a.tool)} {a.target}</span><span className="as-muted">{a.status}</span>
    </li>)}</Rows>}
  </>
}

/** Pending agent actions. The Assistant only shows them; the buttons send the person's own decision to the agents API. */
function Approval({item}: {item: any}) {
  const client = useQueryClient()
  const [done, setDone] = useState('')
  const decide = useMutation({
    mutationFn: (decision: 'approve' | 'reject') => decideAction(item.id, decision, 'from the Assistant'),
    onSuccess: (row, decision) => { setDone(decision === 'approve' ? `Approved: ${row.status}` : 'Rejected'); client.invalidateQueries({queryKey: ['agents']}) },
  })
  return <li className="as-position">
    <div><span className="as-strong">{agentName(item.agent)}: {agentName(item.tool)}</span><small>{item.target} · {item.risk} risk</small></div>
    <p className="as-muted">{item.reason}</p>
    {done ? <span role="status">{done}</span> : <div className="as-right">
      <button type="button" className="button-secondary" disabled={decide.isPending} onClick={() => decide.mutate('approve')}>Approve</button>{' '}
      <button type="button" className="button-secondary" disabled={decide.isPending} onClick={() => decide.mutate('reject')}>Reject</button>
    </div>}
    {decide.error && <p className="as-warn"><AlertTriangle aria-hidden="true" />{decide.error instanceof Error ? decide.error.message : 'Could not send the decision'}</p>}
  </li>
}

function Approvals({card}: {card: Card}) {
  const pending = card.data.pending ?? []
  if (!pending.length) return <p className="as-muted">Nothing is waiting for approval.</p>
  return <Rows>{pending.map((item: any) => <Approval key={item.id} item={item} />)}</Rows>
}

const plainMoney = (value: unknown, currency = 'INR') => typeof value === 'number' ? money(value, currency) : <span>{String(value ?? '—')}</span>
const level = (value: number) => value.toLocaleString('en-IN', {maximumFractionDigits: 2})

/** One trade worked out in code: legs, totals, the shape of the structure and what it is worth at expiry. */
function Breakdown({card}: {card: Card}) {
  const d = card.data
  const cur = d.currency ?? 'INR'
  const shape = d.structure
  return <>
    <table className="as-table">
      <thead><tr><th>Leg</th><th>Action</th><th>Entry</th><th>{d.status === 'open' ? 'Now' : 'Exit'}</th><th>Result</th></tr></thead>
      <tbody>{(d.legs ?? []).map((l: any, i: number) => <tr key={i}><td>{l.leg}</td><td>{l.action}</td><td>{l.entry_price}</td>
        <td>{(d.status === 'open' ? l.price_now : l.exit_price) ?? '—'}</td><td>{money(l.result, cur)}</td></tr>)}</tbody>
    </table>
    <div className="as-stats">
      <span><small>Trade</small>{d.legs_total === null || d.legs_total === undefined ? <b>—</b> : money(d.legs_total, cur)}</span>
      <span><small>Charges</small><b>{signedMoney(-(d.charges ?? 0), cur)}</b></span>
      <span><small>After charges</small>{d.result_after_charges === null || d.result_after_charges === undefined ? <b>—</b> : money(d.result_after_charges, cur)}</span>
    </div>
    {shape && <ul className="as-rows">
      {shape.credit_received && <li><span className="as-muted">Credit taken in</span><span>{money(shape.credit_received, cur)}</span></li>}
      {shape.debit_paid && <li><span className="as-muted">Paid to open</span><span>{money(-shape.debit_paid, cur)}</span></li>}
      <li><span className="as-muted">Most it can make</span><span>{plainMoney(shape.most_it_can_make, cur)}</span></li>
      <li><span className="as-muted">Most it can lose</span><span>{typeof shape.most_it_can_lose === 'number' ? money(-shape.most_it_can_lose, cur) : shape.most_it_can_lose}</span></li>
      {shape.break_even_levels?.length > 0 && <li><span className="as-muted">Break-even</span><span>{shape.break_even_levels.map(level).join(' and ')}</span></li>}
      {d.index_now && <li><span className="as-muted">Index now</span><span>{level(d.index_now)}{d.index_zone ? `, ${d.index_zone}` : ''}</span></li>}
    </ul>}
    {d.expiry_table?.length > 0 && <table className="as-table">
      <thead><tr><th>Index at expiry</th><th>Result before charges</th></tr></thead>
      <tbody>{d.expiry_table.map((r: any) => <tr key={r.index_at_expiry} className={r.is_index_now ? 'as-now' : ''}>
        <td>{level(r.index_at_expiry)}{r.is_index_now ? ' (now)' : ''}</td><td>{money(r.result_before_charges, cur)}</td></tr>)}</tbody>
    </table>}
    {d.status === 'open' && <p className="as-muted">{d.prices_as_of ? `Prices ${d.prices === 'fresh' ? 'live' : 'not live'}, as of ${when(d.prices_as_of)}` : 'No prices yet'}</p>}
  </>
}

const BODIES: Record<string, (props: {card: Card}) => ReactNode> = {
  breakdown: Breakdown, status: Status, strategies: Strategies, positions: Positions, trades: Trades, trade: Trade, orders: Orders, path: Path, market: Market,
  range: Range, fit: Fit, ideas: Ideas, performance: Performance, backtests: Backtests, backtest: Backtest, prepare: Prepare, events: Events, learning: Learning, changes: Changes,
  agents: Agents, approvals: Approvals,
}

export function FactCard({card}: {card: Card}) {
  const Body = BODIES[card.kind]
  return <section className={`as-card as-card-${card.kind}`} aria-label={card.title}>
    <header><b>{card.title}</b>{card.link && card.kind !== 'prepare' && <Link to={card.link} className="as-open" aria-label={`Open ${card.title}`}><ArrowUpRight /></Link>}</header>
    {Body ? <Body card={card} /> : null}
    <footer>{card.source} · {when(card.as_of)}</footer>
  </section>
}
