import {DetailDrawer} from '../../components/ui'
import type {BoardPayload, Candidate} from './types'
import {CheckList, StateBadge, Tile, dash, inr, num, pct, show} from './shared'

// Net P&L at expiry per position after the modelled round-trip cost, from the candidate's own legs.
export function Payoff({c, spot}: {c: Candidate; spot: number | null}) {
  const credit = c.metrics.credit_exec
  const units = c.metrics.units
  if (credit == null || !units || !c.legs.length) return <p className="ss-muted">Payoff unavailable: the candidate cannot be priced.</p>
  const strikes = c.legs.map((l) => l.strike)
  const lo = Math.min(...strikes) - c.width * 1.5
  const hi = Math.max(...strikes) + c.width * 1.5
  const pnl = (s: number) => (credit - c.legs.reduce((acc, l) => {
    const intrinsic = l.right === 'C' ? Math.max(s - l.strike, 0) : Math.max(l.strike - s, 0)
    return acc + (l.side === 'SELL' ? intrinsic : -intrinsic)
  }, 0)) * units - (c.metrics.round_trip_cost ?? 0)
  const xs = Array.from({length: 121}, (_, i) => lo + (hi - lo) * i / 120)
  const ys = xs.map(pnl)
  const ymin = Math.min(...ys, 0), ymax = Math.max(...ys, 0)
  const W = 520, H = 150, pad = 8
  const X = (v: number) => pad + (v - lo) / (hi - lo) * (W - 2 * pad)
  const Y = (v: number) => H - pad - (v - ymin) / ((ymax - ymin) || 1) * (H - 2 * pad)
  const path = xs.map((x, i) => `${i ? 'L' : 'M'}${X(x).toFixed(1)},${Y(ys[i]).toFixed(1)}`).join(' ')
  return <svg className="ss-payoff" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="Net P&L at expiry">
    <line className="zero" x1={pad} x2={W - pad} y1={Y(0)} y2={Y(0)} />
    {spot !== null && spot > lo && spot < hi && <><line className="spot" x1={X(spot)} x2={X(spot)} y1={pad} y2={H - pad} /><text x={X(spot) + 4} y={pad + 10}>spot {num(spot, 0)}</text></>}
    <path className="line" d={path} />
    <text x={pad} y={Y(ymax) + 12}>{inr(ymax)}</text><text x={pad} y={Y(ymin) - 4}>{inr(ymin)}</text>
    {c.legs.filter((l) => l.side === 'SELL').map((l) => <text key={`${l.right}${l.strike}`} x={X(l.strike) - 18} y={H - 2}>{l.strike}{l.right}</text>)}
  </svg>
}

export function DecisionDrawer({board, candidateId, onClose, onCompare, onReview}: {
  board: BoardPayload; candidateId: string | null; onClose: () => void; onCompare: (id: string) => void; onReview: (id: string) => void
}) {
  const c = board.candidates.find((x) => x.candidate_id === candidateId)
  const d = candidateId ? board.decisions[candidateId] : undefined
  if (!c || !d) return null
  const m = c.metrics
  const e = c.engine
  return <DetailDrawer open title={`${c.structure.replaceAll('_', ' ')} · ${c.expiry} (${c.trading_dte ?? dash} trading days) · W${c.width}`}
    subtitle={`${c.candidate_id} · ${c.method} · ${c.instance_name}`} onClose={onClose}
    footer={<div className="ss-row"><button className="button-secondary" onClick={() => onCompare(c.candidate_id)}>Add to compare</button>
      <button className="button-secondary" disabled={!['SELECTED', 'ELIGIBLE'].includes(c.decision)} onClick={() => onReview(c.candidate_id)}>Open in review</button></div>}>
    <div className="ss-page">
      <div className="ss-row"><StateBadge state={c.display_state} rank={c.rank} /><span className="ss-badge ss-retired">{d.decision_mode.replaceAll('_', ' ')}</span><span className="ss-badge ss-awaiting">{d.data_provenance}</span></div>
      <div className="ss-box"><b>{c.decision === 'REJECTED' ? 'Why rejected: ' : c.decision === 'AWAITING' ? 'Why awaiting: ' : 'Why selected / ranked: '}</b>{c.reason}</div>
      {d.failed.length > 0 && <div className="ss-note ss-note-critical">A hard (enforced) constraint failed. Ranking is not applied to this candidate, whatever its scores.</div>}
      {d.decision_mode === 'SHADOW_ONLY' && <div className="ss-note ss-note-shadow">SHADOW-ONLY decision: recorded for validation, cannot be handed off.</div>}
      <div className="ss-tiles">
        <Tile label="Credit exec / mid" value={inr(m.credit_inr)} helper={`exec ${num(m.credit_exec)} · mid ${num(m.credit_mid)} pts · slip ${inr(m.slippage_vs_mid_inr)}`} />
        <Tile label="Max loss" value={inr(m.max_loss_inr)} helper={`${m.lots} lot × ${m.lot_size} = ${m.units} units`} />
        <Tile label="Round-trip cost" value={inr(m.round_trip_cost)} helper={`${m.n_fills} fills · ${m.cost_model} · engine ${inr(m.cost_engine_flat)}`} />
        <Tile label="Net EV" value={inr(m.net_ev_inr)} helper={`gross ${inr(m.gross_ev_inr)} · ${m.ev_vol_source}`} />
        <Tile label="POP · net of cost" value={`${pct(m.pop)} · ${pct(m.pop_net_of_cost)}`} />
        <Tile label="Breach side / either" value={`${pct(m.breach_max_side)} / ${pct(m.breach_either)}`} helper={c.metric_flags.breach_max_side} />
        <Tile label="Breach ITM · touch (either)" value={`${pct(m.breach_itm?.either_side)} · ${pct(m.breach_touch?.either_side)}`} helper={m.breach_touch?.method} />
        <Tile label="TQS · coverage" value={`${num(m.tqs, 1)} · ${pct(m.tqs_coverage, 0)}`} helper="ENGINE 14-factor TQS" />
        <Tile label="Expected move" value={m.expected_move_pts ? `${num(m.expected_move_pts, 0)} pts` : dash} helper={m.short_distance_in_moves ? `shorts at ${show(m.short_distance_in_moves)} moves` : undefined} />
        <Tile label="EV hv20 · ATM IV" value={`${inr(m.ev_by_basis?.realised_vol?.net_ev_inr)} · ${inr(m.ev_by_basis?.atm_iv?.net_ev_inr)}`} />
        <Tile label="Credit / width · / cost" value={`${num(m.credit_to_width, 3)} · ${num(m.credit_to_cost, 2)}`} />
        <Tile label="Net EV / max loss" value={num(m.net_ev_to_max_loss, 4)} helper="ranking key" />
      </div>
      <h3>Payoff at expiry (net of modelled cost)</h3>
      <Payoff c={c} spot={board.market.spot ?? null} />
      <h3>Legs</h3>
      <div className="ss-table-wrap"><table className="ss-table"><thead><tr><th>Side</th><th>Strike</th><th>Bid</th><th>Ask</th><th>IV</th><th>Delta</th><th>OI</th><th>Volume</th><th>Quote age</th></tr></thead>
        <tbody>{c.legs.map((l) => <tr key={`${l.side}${l.strike}${l.right}`}><td>{l.side}</td><td>{l.strike}{l.right}</td><td className="num">{num(l.bid)}</td><td className="num">{num(l.ask)}</td>
          <td className="num">{pct(l.iv)}</td><td className="num">{num(l.delta, 3)}</td><td className="num">{num(l.oi, 0)}</td><td className="num">{num(l.volume, 0)}</td><td className="num">{l.quote_age_s === null ? dash : `${l.quote_age_s}s`}</td></tr>)}</tbody></table></div>
      <h3>Engine view (the trading engine's own verdict on these legs)</h3>
      {!e.available ? <p className="ss-muted">{e.reason}</p> : <div className="ss-box">
        <div><b>{e.verdict_applies === false ? e.verdict_note : e.engine_would_accept ? 'The engine would enter this candidate.' : `The engine would refuse it: ${e.engine_rejection}`}</b></div>
        <div className="ss-muted">TQS {num(e.tqs, 2)} vs threshold {num(e.tqs_threshold, 1)} (graded only) · band {e.decision_band} · size × {show(e.size_multiplier)} · selection score {num(e.selection_score, 5)} · net expected P&amp;L {inr(e.net_expected_pnl)} · routed {show(e.routed)}</div>
        <div className="ss-muted">Hard gate failures: {show(e.gate_failures)} · graded shortfalls: {show(e.graded_shortfalls)} · unmeasured TQS factors: {show(e.tqs_unmeasured_factors)}</div>
        <div className="ss-muted">Entry signal: IV score {show(e.entry_signal?.iv_score)} · breach (settlement at breakevens) {pct(e.entry_signal?.either_breach_probability)} · {show(e.entry_signal?.reasons)}</div>
        <div className="ss-muted">Engine cost basis: {e.cost_basis} = {inr(e.round_trip_cost)} · POP {pct(e.profile?.pop)} · max loss {inr(e.profile?.max_loss)}</div>
      </div>}
      <h3>Failed (enforced) · {d.failed.length}</h3><CheckList checks={d.failed} />
      <h3>Awaiting (input or definition unavailable) · {d.awaiting.length}</h3><CheckList checks={d.awaiting} />
      <h3>Shadow flags (would block when enforced) · {d.shadow_flags.length}</h3><CheckList checks={d.shadow_flags} />
      <details className="ss-details"><summary>Passed · {d.passed.length}</summary><CheckList checks={d.passed} /></details>
      <details className="ss-details"><summary>Not configured (proposal gap) · {d.not_configured.length}</summary><CheckList checks={d.not_configured} /></details>
      <details className="ss-details"><summary>Retired at this stage · {d.retired.length}</summary><CheckList checks={d.retired} /></details>
      {c.notes.length > 0 && <p className="ss-muted">Strike method: {c.notes.join(' · ')}</p>}
    </div>
  </DetailDrawer>
}
