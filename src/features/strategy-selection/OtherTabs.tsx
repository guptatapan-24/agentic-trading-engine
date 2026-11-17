import {useMemo, useState} from 'react'
import {useQuery} from '@tanstack/react-query'
import type {BoardPayload, Candidate, Check} from './types'
import {selectionQueries} from './queries'
import {ModeBadge, ShadowOnlyNote, StateBadge, dash, inr, num, pct, show} from './shared'

// ------------------------------------------------------------------ Compare
const KEY_ROWS: [string, (c: Candidate) => string][] = [
  ['State', (c) => `${c.display_state}${c.rank ? ` · #${c.rank}` : ''}`],
  ['Instance', (c) => c.instance_name],
  ['Structure · expiry', (c) => `${c.structure.replaceAll('_', ' ')} · ${c.expiry} · ${c.trading_dte ?? dash}d · W${c.width}`],
  ['Method', (c) => c.method],
  ['Shorts', (c) => c.legs.filter((l) => l.side === 'SELL').map((l) => `${l.strike}${l.right}`).join(' / ') || dash],
  ['Credit (exec)', (c) => inr(c.metrics.credit_inr)],
  ['Max loss', (c) => inr(c.metrics.max_loss_inr)],
  ['Net EV after cost', (c) => inr(c.metrics.net_ev_inr)],
  ['Net EV / max loss · RANKING KEY', (c) => num(c.metrics.net_ev_to_max_loss, 4)],
  ['POP', (c) => pct(c.metrics.pop)],
  ['Breach side / either', (c) => `${pct(c.metrics.breach_max_side)} / ${pct(c.metrics.breach_either)}`],
  ['TQS (engine)', (c) => num(c.metrics.tqs, 1)],
  ['Credit / width', (c) => num(c.metrics.credit_to_width, 3)],
  ['Credit / cost', (c) => num(c.metrics.credit_to_cost, 2)],
  ['Engine verdict', (c) => (!c.engine.available ? c.engine.reason || dash : c.engine.verdict_applies === false ? 'not applicable: the engine uses the two-sided selector'
    : c.engine.engine_would_accept ? 'would enter' : `would refuse: ${c.engine.engine_rejection}`)],
]

export function CompareTab({board, ids, onAuto, onClear}: {board: BoardPayload; ids: string[]; onAuto: () => void; onClear: () => void}) {
  const [all, setAll] = useState(false)
  const cands = ids.map((id) => board.candidates.find((c) => c.candidate_id === id)).filter(Boolean) as Candidate[]
  const checksFor = (c: Candidate) => {
    const d = board.decisions[c.candidate_id]
    const map = new Map<string, Check>()
    if (d) [...d.failed, ...d.awaiting, ...d.shadow_flags, ...d.passed, ...d.not_configured, ...d.retired, ...d.info].forEach((x) => map.set(`${x.rule_id}:${x.label}`, x))
    return map
  }
  const maps = cands.map(checksFor)
  const ruleKeys = [...new Set(maps.flatMap((mp) => [...mp.keys()]))]
  const diff = ruleKeys.filter((k) => new Set(maps.map((mp) => mp.get(k) ? `${mp.get(k)!.status}|${show(mp.get(k)!.observed)}` : 'none')).size > 1)
  const shown = all ? ruleKeys : diff
  if (!cands.length) return <section className="panel ss-section"><p className="ss-muted">Tick up to three candidates in the Candidates tab, or compare the top candidates automatically.</p>
    <div><button className="button-primary" onClick={onAuto}>Compare top candidates automatically</button></div></section>
  const banners: {cls: string; text: string}[] = []
  cands.forEach((c) => {
    if (c.decision === 'REJECTED') banners.push({cls: 'ss-note-critical', text: `${c.candidate_id} fails a hard constraint (${board.decisions[c.candidate_id]?.failed[0]?.label ?? 'enforced rule'}). It cannot be ranked, even where its scores are higher.`})
    if (c.decision === 'AWAITING') banners.push({cls: 'ss-note-warning', text: `${c.candidate_id} is waiting on data or a definition.`})
    if (c.display_state === 'SHADOW') banners.push({cls: 'ss-note-shadow', text: `${c.candidate_id} is tracked in shadow mode: recorded, not actionable.`})
  })
  const ranked = cands.filter((c) => c.rank).sort((a, b) => (a.rank ?? 0) - (b.rank ?? 0))
  for (let i = 0; i + 1 < ranked.length; i++) {
    const a = ranked[i], b = ranked[i + 1]
    if (a.instance_id !== b.instance_id) banners.push({cls: '', text: `${a.candidate_id} and ${b.candidate_id} belong to different instances and are ranked separately.`})
    else banners.push({cls: '', text: `${a.candidate_id} ranks above ${b.candidate_id}: net EV / max loss ${num(a.metrics.net_ev_to_max_loss, 4)} vs ${num(b.metrics.net_ev_to_max_loss, 4)} (tie-breaks: POP, then lower breach).`})
  }
  return <section className="panel ss-section">
    <div className="ss-row"><h3>D · Candidate comparison: hard constraints first, ranking second</h3><span style={{marginLeft: 'auto'}} className="ss-row"><button className="button-secondary" onClick={onAuto}>Compare top automatically</button><button className="button-secondary" onClick={onClear}>Clear</button></span></div>
    {banners.map((b) => <div key={b.text} className={`ss-note ${b.cls}`}>{b.text}</div>)}
    <div className="ss-table-wrap"><table className="ss-table ss-compare">
      <thead><tr><th>Field</th>{cands.map((c) => <th key={c.candidate_id}>{c.candidate_id}</th>)}</tr></thead>
      <tbody>
        {KEY_ROWS.map(([label, fn]) => <tr key={label}><td>{label}</td>{cands.map((c) => <td key={c.candidate_id}>{label === 'State' ? <StateBadge state={c.display_state} rank={c.rank} /> : fn(c)}</td>)}</tr>)}
        <tr><td colSpan={cands.length + 1}><div className="ss-row"><b>Rule by rule · {all ? 'all rules' : 'only rules that differ'} ({shown.length} of {ruleKeys.length})</b><button className="button-secondary" onClick={() => setAll(!all)}>{all ? 'Only differences' : 'Show all rules'}</button></div></td></tr>
        {shown.map((k) => <tr key={k}><td>{k.split(':').slice(1).join(':')} <code>{k.split(':')[0]}</code></td>{maps.map((mp, i) => {
          const x = mp.get(k)
          return <td key={i}>{x ? <><span className={`ss-badge ${x.status === 'PASS' ? 'ss-selected' : x.status === 'FAIL' ? 'ss-rejected' : 'ss-awaiting'}`}>{x.status}</span> <ModeBadge mode={x.mode} /> {show(x.observed)}</> : dash}</td>
        })}</tr>)}
      </tbody></table></div>
  </section>
}

// ------------------------------------------------------------------ Review & handoff (shadow only)
export function ReviewTab({board, candidateId}: {board: BoardPayload; candidateId: string | null}) {
  const c = board.candidates.find((x) => x.candidate_id === candidateId) ||
    board.candidates.find((x) => x.decision === 'SELECTED')
  const steps = [['1 · Selection', 'Board ranks eligible candidates'], ['2 · Review', 'Legs, limit prices, risk and exit plan'],
    ['3 · Approval', 'Disabled in this release (shadow only)'], ['4 · Handoff', 'Disabled: no order is ever placed from this board']]
  if (!c) return <section className="panel ss-section"><ShadowOnlyNote /><p className="ss-muted">No SELECTED or ELIGIBLE candidate in this run.</p></section>
  const credit = c.metrics.credit_exec as number | undefined
  const lossMult = Number(board.exit_plan.items.find((i) => i.param === 'exit_plan.loss_limit_credit_multiple')?.value ?? 2)
  const target = Number(board.exit_plan.items.find((i) => i.param === 'exit_plan.profit_target_pct_max_profit')?.value ?? 0.6)
  return <div className="ss-page">
    <div className="ss-steps">{steps.map(([t, s], i) => <div key={t} className={i === 1 ? 'active' : ''}><b>{t}</b><small>{s}</small></div>)}</div>
    <div className="ss-grid-cards">
      <section className="panel ss-section">
        <h3>F · Trade review</h3>
        <div className="ss-row"><strong>{c.structure.replaceAll('_', ' ')} · {c.expiry} · {c.instance_name}</strong><StateBadge state={c.display_state} rank={c.rank} /><span className="ss-badge ss-awaiting">{board.market.provenance} PRICES</span></div>
        <table className="ss-table"><thead><tr><th>Side</th><th>Leg</th><th>Limit px</th><th>Qty</th></tr></thead>
          <tbody>{c.legs.map((l) => <tr key={`${l.side}${l.strike}${l.right}`}><td>{l.side}</td><td>{l.strike}{l.right} {l.expiry}</td><td className="num">{num(l.side === 'SELL' ? l.bid : l.ask)}</td><td className="num">{c.metrics.units ?? dash}</td></tr>)}</tbody></table>
        <div className="ss-tiles">
          <div className="ss-tile"><span>Net credit limit</span><strong>{num(credit)} pts</strong></div>
          <div className="ss-tile"><span>Max loss</span><strong>{inr(c.metrics.max_loss_inr)}</strong></div>
          <div className="ss-tile"><span>Net EV</span><strong>{inr(c.metrics.net_ev_inr)}</strong></div>
          <div className="ss-tile"><span>POP / breach</span><strong>{pct(c.metrics.pop)} / {pct(c.metrics.breach_max_side)}</strong></div>
        </div>
        <h3>Exit plan handed to position management (plan s9, test values)</h3>
        <p className="ss-muted">{board.exit_plan.note}</p>
        {board.exit_plan.items.map((i) => <div key={i.param} className="ss-box"><b>{i.label}</b>
          <div className="ss-muted">{i.param === 'exit_plan.loss_limit_credit_multiple' && credit != null ? `≥ ${num(credit * lossMult)} pts (${lossMult}× credit)` : ''}
            {i.param === 'exit_plan.profit_target_pct_max_profit' && credit != null ? `≤ ${num(credit * (1 - target))} pts to close (${pct(target, 0)} of max profit)` : ''}
            {i.value === null ? 'Undefined in the plan (gap)' : ''} · {i.status} · {i.source}</div></div>)}
      </section>
      <section className="panel ss-section">
        <h3>Approval &amp; execution handoff</h3>
        <ShadowOnlyNote />
        {[['Run mode is PAPER_HANDOFF', false], ['Decision is SELECTED or ELIGIBLE', ['SELECTED', 'ELIGIBLE'].includes(c.decision)],
          ['Instance is FLAT (no pending order / open position)', board.instances.find((i) => i.instance_id === c.instance_id)?.state === 'FLAT'],
          ['Re-evaluated at approval time (server side)', false]].map(([label, ok]) => <div key={String(label)} className={`ss-check ss-check-${ok ? 'pass' : 'fail'}`}><span className="ss-check-icon">{ok ? '✓' : '✕'}</span><div className="ss-check-body">{label}</div></div>)}
        <button className="button-primary" disabled title="Shadow only: approval is disabled in this release">Approve &amp; queue handoff</button>
      </section>
    </div>
  </div>
}

// ------------------------------------------------------------------ Shadow log
export function ShadowTab({portfolioId}: {portfolioId: number | null}) {
  const query = useQuery(selectionQueries.shadow(portfolioId))
  const data = query.data
  if (query.isLoading) return <section className="panel ss-section"><p className="ss-muted">Loading shadow log…</p></section>
  if (!data) return <section className="panel ss-section"><p className="ss-muted">Shadow log unavailable{query.error ? `: ${(query.error as Error).message}` : ''}.</p></section>
  return <section className="panel">
    <div className="ss-section">
      <h3>Shadow log · every candidate, accepted and rejected, recorded without execution</h3>
      <p className="ss-muted">{data.note} Showing {data.rows.length} of {data.total}.</p>
      <div className="ss-row">{Object.keys(data.summary).length ? Object.entries(data.summary).map(([k, v]) => <span key={k} className="ss-badge ss-retired">{k}: n={v.n} · avg {inr(v.avg_net_pnl)} · {v.pct_profitable}% profitable</span>)
        : <span className="ss-muted">No settled outcomes yet: outcomes settle after each expiry from the underlying's close.</span>}</div>
    </div>
    <div className="ss-table-wrap"><table className="ss-table"><thead><tr><th>Run</th><th>Slot · regime</th><th>Candidate</th><th>Decision</th><th>Engine</th><th>Shadow flags</th><th>Pred. POP</th><th>Pred. net EV</th><th>Executed</th><th>Outcome</th><th>Settle</th><th>Net P&amp;L</th></tr></thead>
      <tbody>{data.rows.map((r) => <tr key={`${r.run_id}-${r.candidate_id}`}>
        <td>#{r.run_id}<small>{r.run_created_at.slice(0, 16).replace('T', ' ')} · {r.trigger}</small></td>
        <td>{r.decision_slot || dash}<small>{r.regime}</small></td>
        <td>{r.candidate_id}<small>{r.instance_name}</small></td>
        <td><StateBadge state={r.decision} rank={r.rank} /></td>
        <td>{r.engine_would_accept === null ? dash : r.engine_would_accept ? 'would enter' : 'would refuse'}</td>
        <td className="reason">{r.shadow_flags.join(', ') || dash}</td>
        <td className="num">{pct(r.predicted_pop)}</td><td className="num">{inr(r.predicted_net_ev)}</td>
        <td>no</td><td><StateBadge state={r.outcome_status} /></td>
        <td className="num">{num(r.settlement_price)}</td>
        <td className={`num ${(r.outcome_net_pnl ?? 0) >= 0 ? 'pos' : 'neg'}`}>{inr(r.outcome_net_pnl)}</td>
      </tr>)}</tbody></table></div>
  </section>
}

// ------------------------------------------------------------------ Configuration
export function ConfigTab({board, overrides, onOverride}: {board: BoardPayload; overrides: Record<string, unknown>; onOverride: (path: string, value: unknown) => void}) {
  const [filter, setFilter] = useState('')
  const rows = useMemo(() => board.config.parameters.filter((p) => !filter || p.path.includes(filter) || p.source.toLowerCase().includes(filter.toLowerCase())), [board, filter])
  return <section className="panel">
    <div className="ss-section">
      <h3>Rule registry · {board.config.version} · stage {board.config.rollout_stage}</h3>
      <p className="ss-muted">Only proposal test values can be selected; any other value is refused (CONFIG_REJECTED). Undefined thresholds cannot be set here: they are open questions for the desk. Changing a value re-evaluates the board on the same frozen inputs. These settings govern the board only; the engine's own parameters are unchanged.</p>
      <div className="ss-filters" style={{padding: 0, border: 0}}><input type="search" placeholder="Filter parameters" aria-label="Filter parameters" value={filter} onChange={(e) => setFilter(e.target.value)} /></div>
    </div>
    <div className="ss-table-wrap"><table className="ss-table"><thead><tr><th>Parameter</th><th>Value / test value</th><th>Status</th><th>Mode @ stage</th><th>Phase</th><th>Source</th></tr></thead>
      <tbody>{rows.map((p) => <tr key={p.path}>
        <td><code>{p.path}</code></td>
        <td onClick={(e) => e.stopPropagation()}>{p.test_values ? <select value={JSON.stringify(overrides[p.path] ?? p.value)} onChange={(e) => onOverride(p.path, JSON.parse(e.target.value))}>
          {p.test_values.map((v) => <option key={JSON.stringify(v)} value={JSON.stringify(v)}>{show(v)}</option>)}</select> : show(p.value)}
          {p.overridden && <span className="ss-badge ss-eligible">OVERRIDE</span>}</td>
        <td><span className={`ss-badge ${p.status === 'UNDEFINED' ? 'ss-rejected' : p.status === 'IMPLEMENTATION_DEFAULT' ? 'ss-awaiting' : p.status === 'PROPOSED_TEST_VALUE' ? 'ss-shadow' : 'ss-retired'}`}>{p.status.replaceAll('_', ' ')}</span></td>
        <td><ModeBadge mode={p.mode} /></td><td className="num">{p.phase ?? dash}</td><td className="reason">{p.source}</td>
      </tr>)}</tbody></table></div>
  </section>
}
