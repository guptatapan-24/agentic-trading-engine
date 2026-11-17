import {useMemo, useState} from 'react'
import type {BoardPayload, Candidate} from './types'
import {Flag, StateBadge, dash, inr, num, pct} from './shared'

export function CandidatesTab({board, compare, onToggleCompare, onOpen}: {
  board: BoardPayload; compare: string[]; onToggleCompare: (id: string) => void; onOpen: (id: string) => void
}) {
  const [structure, setStructure] = useState('ALL')
  const [state, setState] = useState('ALL')
  const [expiry, setExpiry] = useState('ALL')
  const [method, setMethod] = useState('ALL')
  const [search, setSearch] = useState('')
  const [showRejected, setShowRejected] = useState(true)
  const structures = useMemo(() => [...new Set(board.candidates.map((c) => c.structure))], [board])
  const expiries = useMemo(() => [...new Set(board.candidates.map((c) => c.expiry))].sort(), [board])
  const methods = useMemo(() => [...new Set(board.candidates.map((c) => c.method))], [board])
  const maxAge = Number(board.config.parameters.find((p) => p.path === 'data.max_quote_age_seconds')?.value ?? 300)
  const rows = useMemo(() => {
    const order: Record<string, number> = {SELECTED: 0, ELIGIBLE: 1, AWAITING: 2, REJECTED: 3}
    return board.candidates
      .filter((c) => structure === 'ALL' || c.structure === structure)
      .filter((c) => state === 'ALL' || c.display_state === state || c.decision === state)
      .filter((c) => expiry === 'ALL' || c.expiry === expiry)
      .filter((c) => method === 'ALL' || c.method === method)
      .filter((c) => showRejected || c.decision !== 'REJECTED')
      .filter((c) => !search || `${c.candidate_id} ${c.reason} ${c.instance_name}`.toLowerCase().includes(search.toLowerCase()))
      .sort((a, b) => (order[a.decision] - order[b.decision]) || a.instance_id - b.instance_id || (a.rank ?? 99) - (b.rank ?? 99))
  }, [board, structure, state, expiry, method, search, showRejected])

  return <section className="panel">
    <div className="ss-filters">
      <input type="search" placeholder="Search candidate or reason" value={search} onChange={(e) => setSearch(e.target.value)} aria-label="Search candidates" />
      <select value={structure} onChange={(e) => setStructure(e.target.value)} aria-label="Structure"><option value="ALL">All structures</option>{structures.map((s) => <option key={s} value={s}>{s.replaceAll('_', ' ')}</option>)}</select>
      <select value={state} onChange={(e) => setState(e.target.value)} aria-label="State"><option value="ALL">All states</option>{['SELECTED', 'ELIGIBLE', 'SHADOW', 'AWAITING', 'REJECTED'].map((s) => <option key={s}>{s}</option>)}</select>
      <select value={expiry} onChange={(e) => setExpiry(e.target.value)} aria-label="Expiry"><option value="ALL">All expiries</option>{expiries.map((e) => <option key={e}>{e}</option>)}</select>
      <select value={method} onChange={(e) => setMethod(e.target.value)} aria-label="Strike method"><option value="ALL">All strike methods</option>{methods.map((m) => <option key={m}>{m}</option>)}</select>
      <label className="ss-row ss-muted"><input type="checkbox" checked={showRejected} onChange={(e) => setShowRejected(e.target.checked)} /> Show rejected</label>
      <span className="ss-muted" style={{marginLeft: 'auto'}}>{rows.length} of {board.candidates.length} · tick up to 3 rows to compare · click a row for its decision record</span>
    </div>
    <div className="ss-table-wrap">
      <table className="ss-table">
        <thead><tr>
          <th aria-label="Compare" /><th>State</th><th>Rank</th><th>Structure · instance</th><th>Method</th><th>Expiry · DTE</th><th>Short / long</th>
          <th>Credit</th><th>Max risk</th><th>POP</th><th>Breach side / either</th><th>Breach ITM · touch</th><th>TQS</th><th>Net EV</th><th>EV hv20 · ATM IV</th>
          <th>Credit / risk</th><th>Credit / cost</th><th>Cost stat · engine</th><th>Quotes</th><th>Engine verdict</th><th>Decision reason</th>
        </tr></thead>
        <tbody>{rows.map((c) => <Row key={c.candidate_id} c={c} maxAge={maxAge} ticked={compare.includes(c.candidate_id)}
          disableTick={!compare.includes(c.candidate_id) && compare.length >= 3} onTick={() => onToggleCompare(c.candidate_id)} onOpen={() => onOpen(c.candidate_id)} />)}</tbody>
      </table>
    </div>
    <div className="ss-legend">CALCULATED = from executable bid/ask · ESTIMATED = model output · ENGINE = the trading engine's own selector code · — = unavailable, never treated as a pass · Shadow only: nothing on this board is executed.</div>
  </section>
}

function quoteStatus(c: Candidate, maxAge: number): string {
  if (!c.legs.length) return 'MISSING'
  if (c.legs.some((l) => l.bid === null || l.ask === null)) return 'MISSING'
  if (c.legs.some((l) => (l.quote_age_s ?? 0) > maxAge)) return 'STALE'
  return 'FRESH'
}

function Row({c, maxAge, ticked, disableTick, onTick, onOpen}: {c: Candidate; maxAge: number; ticked: boolean; disableTick: boolean; onTick: () => void; onOpen: () => void}) {
  const m = c.metrics
  const shorts = c.legs.filter((l) => l.side === 'SELL').map((l) => `${l.strike}${l.right}`).join('/')
  const longs = c.legs.filter((l) => l.side === 'BUY').map((l) => `${l.strike}${l.right}`).join('/')
  const q = quoteStatus(c, maxAge)
  const e = c.engine
  return <tr onClick={onOpen}>
    <td onClick={(ev) => ev.stopPropagation()}><input type="checkbox" checked={ticked} disabled={disableTick} onChange={onTick} aria-label={`Compare ${c.candidate_id}`} /></td>
    <td><StateBadge state={c.display_state} /></td>
    <td className="num">{c.rank ? `#${c.rank}` : dash}<small>{e.verdict_applies === false ? 'engine: selector' : <>engine {c.engine_rank ? `#${c.engine_rank}` : dash}</>}</small></td>
    <td><strong>{c.structure.replaceAll('_', ' ')}</strong><small>{c.instance_name} · W{c.width}</small></td>
    <td>{c.method}<small>{c.template_key}</small></td>
    <td>{c.expiry}<small>{c.trading_dte ?? dash} trading days</small></td>
    <td><strong>{shorts || dash}</strong><small>{longs}</small></td>
    <td className="num">{inr(m.credit_inr)}<Flag flag={c.metric_flags.credit_exec} /></td>
    <td className="num">{inr(m.max_loss_inr)}</td>
    <td className="num">{pct(m.pop)}<Flag flag={c.metric_flags.pop} /></td>
    <td className="num">{pct(m.breach_max_side)} / {pct(m.breach_either)}<Flag flag={c.metric_flags.breach_max_side} /></td>
    <td className="num">{pct(m.breach_itm?.either_side)} · {pct(m.breach_touch?.either_side)}</td>
    <td className="num">{num(m.tqs, 1)}<small>cov {pct(m.tqs_coverage, 0)}</small></td>
    <td className={`num ${(m.net_ev_inr ?? 0) >= 0 ? 'pos' : 'neg'}`}>{inr(m.net_ev_inr)}<Flag flag={c.metric_flags.net_ev_inr} /></td>
    <td className="num">{inr(m.ev_by_basis?.realised_vol?.net_ev_inr)} · {inr(m.ev_by_basis?.atm_iv?.net_ev_inr)}</td>
    <td className="num">{num(m.credit_to_max_loss, 3)}</td>
    <td className="num">{num(m.credit_to_cost, 2)}</td>
    <td className="num">{inr(m.cost_statutory)} · {inr(m.cost_engine_flat)}</td>
    <td><span className={`ss-badge ${q === 'FRESH' ? 'ss-selected' : q === 'STALE' ? 'ss-rejected' : 'ss-awaiting'}`}>{q}</span></td>
    <td>{!e.available ? <small>{e.reason}</small> : e.verdict_applies === false ? <>
      <span className="ss-badge ss-awaiting">SELECTOR PATH</span><small title={e.verdict_note}>engine picks its own strikes</small></> : <>
      <span className={`ss-badge ${e.engine_would_accept ? 'ss-selected' : 'ss-rejected'}`}>{e.engine_would_accept ? 'WOULD ENTER' : 'WOULD REFUSE'}</span>
      <small>{e.decision_band} · score {num(e.selection_score, 4)}</small></>}</td>
    <td className="reason">{c.reason}</td>
  </tr>
}
