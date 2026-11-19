import {useMemo, useState} from 'react'
import {DetailDrawer} from '../../components/ui'
import type {Opportunity, Run} from './types'
import {CheckRows, FitBadge, STAGES, STAGE_LABEL, StageBadge, groupChecks, inr, num, pct, value} from './shared'

export function allOpportunities(run: Run | null): Opportunity[] {
  return Object.values(run?.strategies || {}).flatMap((s) => s.opportunities)
}

function freshness(o: Opportunity) {
  const ages = o.legs.map((l) => l.quote_age_s).filter((x): x is number => typeof x === 'number')
  if (!o.legs.length || ages.length !== o.legs.length) return {label: 'UNAVAILABLE', tone: 'se-tone-warning'}
  const max = Math.max(...ages)
  return max <= 300 ? {label: 'FRESH', tone: 'se-tone-positive'} : {label: `STALE ${Math.round(max)}s`, tone: 'se-tone-critical'}
}

export function OpportunitiesTab({run, compare, onToggleCompare}: {run: Run | null; compare: string[]; onToggleCompare: (id: string) => void}) {
  const [stage, setStage] = useState('ALL')
  const [search, setSearch] = useState('')
  const [open, setOpen] = useState<string | null>(null)
  const rows = useMemo(() => allOpportunities(run)
    .filter((o) => stage === 'ALL' || o.stage === stage)
    .filter((o) => !search || `${o.strategy} ${o.description}`.toLowerCase().includes(search.toLowerCase()))
    .sort((a, b) => STAGES.indexOf(b.stage) - STAGES.indexOf(a.stage) || (b.rank_key ?? -9) - (a.rank_key ?? -9)), [run, stage, search])
  const current = allOpportunities(run).find((o) => o.candidate_id === open) || null

  if (!run) return <section className="panel se-section"><p className="se-muted">No evaluation yet.</p></section>
  return <section className="panel se-section">
    <div className="se-row se-filters">
      <input aria-label="Search" placeholder="Search strategy or instrument" value={search} onChange={(e) => setSearch(e.target.value)} />
      <select aria-label="Stage" value={stage} onChange={(e) => setStage(e.target.value)}><option value="ALL">All stages</option>
        {[...STAGES].reverse().map((s) => <option key={s} value={s}>{STAGE_LABEL[s]}</option>)}</select>
      <span className="se-muted">Run {run.run_id} · {run.as_of?.replace('T', ' ').slice(0, 16)} · tick up to 3 to compare</span>
    </div>
    {!rows.length && <p className="se-muted">{run.connected ? 'No candidates for this filter.' : 'IBKR disconnected: nothing evaluated.'}</p>}
    {!!rows.length && <div className="se-scroll"><table className="se-table se-opps"><thead><tr><th /><th>Stage</th><th>Strategy · instrument</th><th>Regime fit</th>
      <th>Net EV</th><th>Max loss</th><th>POP</th><th>Capital</th><th>Data</th><th>Why</th></tr></thead>
      <tbody>{rows.map((o) => { const f = freshness(o); return <tr key={o.candidate_id} onClick={() => setOpen(o.candidate_id)}>
        <td onClick={(e) => e.stopPropagation()}><input type="checkbox" aria-label={`Compare ${o.candidate_id}`} checked={compare.includes(o.candidate_id)}
          disabled={!compare.includes(o.candidate_id) && compare.length >= 3} onChange={() => onToggleCompare(o.candidate_id)} /></td>
        <td><StageBadge stage={o.stage} /></td><td><b>{o.description}</b><div className="se-sub">{o.strategy}</div></td>
        <td><FitBadge fit={o.regime_fit} /></td><td className="se-mono">{inr(o.net_ev)}</td><td className="se-mono">{inr(o.max_loss)}</td>
        <td className="se-mono">{pct(o.pop)}</td><td className="se-mono">{inr(o.capital_required)}</td>
        <td><span className={`se-badge ${f.tone}`}><span />{f.label}</span></td>
        <td className="se-why">{o.blockers.length ? o.blockers.slice(0, 2).join('; ') : o.stage === 'EXECUTION_ELIGIBLE' ? 'All conditions met' : '—'}</td></tr> })}</tbody></table></div>}
    <CandidateDrawer o={current} onClose={() => setOpen(null)} />
  </section>
}

const BAR = ['Suitable', 'Signal', 'Validated', 'Approved for review', 'Execution eligible']
function barIndex(stage: string) {
  return {UNSUITABLE: 0, NO_SIGNAL: 1, REJECTED: 2, AWAITING_DATA: 2, VALIDATED: 3, APPROVED_FOR_REVIEW: 4, EXECUTION_ELIGIBLE: 5}[stage] ?? 0
}

export function CandidateDrawer({o, onClose}: {o: Opportunity | null; onClose: () => void}) {
  if (!o) return null
  const reached = barIndex(o.stage)
  const g = groupChecks(o.checks, o.risk_checks || [])
  const breach = o.breach ?? (o.metrics?.breach_max_side as number | undefined)
  return <DetailDrawer open title={o.description} subtitle={`${o.strategy} · ${o.candidate_id}`} onClose={onClose}>
    <div className="se-stagebar">{BAR.map((b, i) => <span key={b} className={i < reached ? 'done' : i === reached && o.stage !== 'EXECUTION_ELIGIBLE' ? 'stop' : ''}>{b}</span>)}</div>
    {o.stage !== 'EXECUTION_ELIGIBLE' && <div className="se-note se-note-critical"><b>Stops here because:</b> {o.blockers.join('; ') || STAGE_LABEL[o.stage]}</div>}
    {o.stage === 'EXECUTION_ELIGIBLE' && <div className="se-note"><b>Execution eligible.</b> Queued position {o.exec_rank ?? '—'} for automatic submission.</div>}
    <div className="se-tiles">
      <div><span>Entry net / unit</span><strong>{num(o.entry_net)}</strong><small>{(o.entry_net ?? 0) >= 0 ? 'credit' : 'debit'}</small></div>
      <div><span>Max loss</span><strong>{inr(o.max_loss)}</strong></div>
      <div><span>Net EV</span><strong>{inr(o.net_ev)}</strong><small>{o.flags?.net_ev}</small></div>
      <div><span>POP</span><strong>{pct(o.pop)}</strong></div>
      <div><span>Breach</span><strong>{pct(breach)}</strong></div>
      <div><span>Capital</span><strong>{inr(o.capital_required)}</strong></div>
    </div>
    <h3>Legs</h3>
    <table className="se-table"><thead><tr><th>Side</th><th>Contract</th><th>Bid</th><th>Ask</th><th>Delta</th><th>Age</th></tr></thead>
      <tbody>{o.legs.map((l, i) => <tr key={i}><td>{l.side}</td><td className="se-mono">{l.strike ? `${l.strike}${l.right} ${l.expiry}` : l.symbol || l.sec_type}</td>
        <td className="se-mono">{num(l.bid)}</td><td className="se-mono">{num(l.ask)}</td><td className="se-mono">{num(l.delta, 3)}</td>
        <td className="se-mono">{l.quote_age_s == null ? '—' : `${Math.round(l.quote_age_s)}s`}</td></tr>)}</tbody></table>
    <p className="se-muted">Legs must be quoted within 15 s of each other; every leg is re-quoted (≤ 15 s old, spread ≤ 5%) before an order.</p>
    <h3>Exit plan the engine will follow</h3>
    {['iron_condor', 'put_credit_spread', 'call_credit_spread', 'iron_butterfly', 'delta_put_credit_spread', 'cash_secured_put'].includes(o.source_strategy || o.strategy) && (o.entry_net ?? 0) > 0
      ? <p className="se-note">Credit structure: exits through the terminal's existing exit gate (hard stop at 50% of max loss, expiry-day exit at 14:45, {o.strategy === 'rps_auto_selector' ? 'MAX_EV profile' : 'FAVOURABLE profile: 90% profit lock, 80% expiry-eve lock from 14:30, 35-point giveback guard after a 70% peak'}, stale-quote emergency exit). Exit orders are market orders, like the live engine.</p>
      : null}
    <table className="se-table"><tbody>{Object.entries(o.exit_plan || {}).map(([k, v]) => <tr key={k}><td>{k.replaceAll('_', ' ')}</td><td className="se-mono">{value(v)}</td></tr>)}</tbody></table>
    <details open={g.failed.length > 0}><summary>Failed (enforced) ({g.failed.length})</summary><CheckRows checks={g.failed} /></details>
    <details open={g.awaiting.length > 0}><summary>Awaiting data ({g.awaiting.length})</summary><CheckRows checks={g.awaiting} /></details>
    <details><summary>Portfolio risk checks R0–R8 ({g.risk.length})</summary><CheckRows checks={g.risk} /></details>
    <details><summary>Shadow flags ({g.shadow.length})</summary><CheckRows checks={g.shadow} /></details>
    <details><summary>Passed ({g.passed.length})</summary><CheckRows checks={g.passed} /></details>
    {g.other.length > 0 && <details><summary>Information, retired and not configured ({g.other.length})</summary><CheckRows checks={g.other} /></details>}
    <h3>Ranking</h3>
    <p>{o.rank_reason || (o.rank_key == null ? 'No model EV (futures / allocation): ordered by regime fit only.' : 'Not ranked: hard checks decide first.')}
      {o.rank_key != null && <> · net EV per rupee of maximum loss <b className="se-mono">{num(o.rank_key, 4)}</b></>}</p>
    {Array.isArray(o.metrics?.selection_explanation) && <><h3>Selector explanation</h3>
      <ul className="se-list">{(o.metrics.selection_explanation as string[]).map((x, i) => <li key={i}>{x}</li>)}</ul></>}
  </DetailDrawer>
}
