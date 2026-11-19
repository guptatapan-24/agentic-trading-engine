import type {Opportunity, Run} from './types'
import {FitBadge, StageBadge, inr, num, pct} from './shared'
import {allOpportunities} from './OpportunitiesTab'

const ROWS: {label: string; get: (o: Opportunity) => React.ReactNode}[] = [
  {label: 'Stage', get: (o) => <StageBadge stage={o.stage} />},
  {label: 'Strategy', get: (o) => o.strategy},
  {label: 'Instrument', get: (o) => o.instrument},
  {label: 'Regime fit', get: (o) => <FitBadge fit={o.regime_fit} />},
  {label: 'Net EV', get: (o) => inr(o.net_ev)},
  {label: 'Max loss', get: (o) => inr(o.max_loss)},
  {label: 'EV per ₹ at risk', get: (o) => num(o.rank_key, 4)},
  {label: 'POP', get: (o) => pct(o.pop)},
  {label: 'Capital required', get: (o) => inr(o.capital_required)},
  {label: 'Defined risk', get: (o) => (o.defined_risk ? 'yes' : 'no')},
  {label: 'Failed checks', get: (o) => o.checks.filter((c) => c.blocks).map((c) => c.label).join('; ') || 'none'},
  {label: 'Risk blockers', get: (o) => (o.risk_checks || []).filter((c) => c.blocks || c.awaits).map((c) => c.label).join('; ') || 'none'},
  {label: 'Blocked by', get: (o) => o.blockers.join('; ') || 'nothing: execution eligible'},
]

export function CompareTab({run, ids, onClear}: {run: Run | null; ids: string[]; onClear: () => void}) {
  const all = allOpportunities(run)
  const picked = ids.map((id) => all.find((o) => o.candidate_id === id)).filter((x): x is Opportunity => Boolean(x))
  return <section className="panel se-section">
    <h3>Side-by-side</h3>
    <p className="se-muted">Hard checks decide first; ranking (net EV per rupee of maximum loss) only orders candidates that passed.</p>
    {ids.length > picked.length && <div className="se-note se-note-warning">{ids.length - picked.length} selected candidate(s) are not in the latest run.</div>}
    {!picked.length ? <p className="se-muted">Tick up to three rows on the Opportunities tab.</p> :
      <div className="se-scroll"><table className="se-table"><thead><tr><th>Field</th>{picked.map((o) => <th key={o.candidate_id}>{o.description}</th>)}</tr></thead>
        <tbody>{ROWS.map((r) => <tr key={r.label}><td>{r.label}</td>{picked.map((o) => <td key={o.candidate_id}>{r.get(o)}</td>)}</tr>)}</tbody></table></div>}
    <div><button className="button-secondary" onClick={onClear} disabled={!ids.length}>Clear selection</button></div>
  </section>
}
