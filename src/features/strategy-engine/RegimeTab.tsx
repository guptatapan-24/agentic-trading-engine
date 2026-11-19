import {useQuery} from '@tanstack/react-query'
import {ErrorState, Skeleton} from '../../components/ui'
import {engineQueries} from './queries'
import {REGIME_LABEL, value, when} from './shared'

export function RegimeTab() {
  const q = useQuery(engineQueries.regime())
  if (q.isLoading) return <Skeleton lines={8} height={420} />
  if (q.error || !q.data) return <ErrorState title="Regime analysis unavailable" error={q.error} onRetry={() => void q.refetch()} />
  const {current, history, transitions, regimes, matrix, hysteresis_rule} = q.data
  const dims = Object.entries(current?.dimensions || {})
  const timeline = [...history].reverse().slice(-120)

  return <div className="se-regime-grid">
    <section className="panel se-section">
      <h3>Dimensions behind the current reading</h3>
      <p className="se-muted">Only observed values are used; an unavailable dimension is shown as such and never estimated.</p>
      {!dims.length && <p className="se-muted">{current?.data_uncertain ? `UNCERTAIN: ${current.evidence.join('; ')}` : 'No evaluation yet.'}</p>}
      {!!dims.length && <table className="se-table"><thead><tr><th>Dimension</th><th>Value</th><th>Reading</th><th>Note</th></tr></thead>
        <tbody>{dims.map(([k, d]) => <tr key={k}><td>{k.replaceAll('_', ' ')}</td><td className="se-mono">{d.available ? value(d.value) : '—'}</td>
          <td><span className={`se-badge ${d.available ? 'se-tone-accent' : 'se-tone-warning'}`}><span />{d.available ? d.reading : 'UNAVAILABLE'}</span></td>
          <td className="se-sub">{d.note}</td></tr>)}</tbody></table>}
    </section>

    <section className="panel se-section">
      <h3>Recent regimes</h3>
      <p className="se-muted">Confirmed regime per evaluation (oldest → newest).</p>
      <div className="se-timeline">{timeline.map((h, i) => <span key={i} className={`se-regime-${h.confirmed}`} title={`${when(h.ts)} · ${h.confirmed} (observed ${h.observed}, ${h.trigger}${h.counted ? ', counted' : ''})`} />)}</div>
      <div className="se-legend">{regimes.map((r) => <span key={r}><i className={`se-regime-${r}`} />{REGIME_LABEL(r)}</span>)}</div>
      <h3>Transitions</h3>
      {!transitions.length ? <p className="se-muted">No confirmed transitions recorded.</p> :
        <ul className="se-list">{transitions.map((t, i) => <li key={i}>{when(t.ts)}: {REGIME_LABEL(t.from)} → {REGIME_LABEL(t.to)}</li>)}</ul>}
      <div className="se-note">{hysteresis_rule}</div>
    </section>

    <section className="panel se-section se-span-2">
      <h3>How regimes influence strategy selection</h3>
      <p className="se-muted">● suitable (eligible for auto-execution) · ○ conditional (can reach "Approved for review" only) · blank = unsuitable. The strategy's own conditions always decide after this.</p>
      <div className="se-scroll"><table className="se-table se-matrix"><thead><tr><th>Strategy</th>{regimes.map((r) =>
        <th key={r} className={current?.confirmed === r ? 'se-current' : ''}>{REGIME_LABEL(r)}</th>)}</tr></thead>
        <tbody>{Object.entries(matrix).map(([sid, m]) => <tr key={sid}><td>{m.name}</td>{regimes.map((r) => {
          const mark = m.suitable.includes(r) ? '●' : (m.conditional || []).includes(r) ? '○' : '·'
          return <td key={r} className={`${current?.confirmed === r ? 'se-current' : ''} ${mark === '●' ? 'se-suit' : mark === '○' ? 'se-cond' : 'se-unsuit'}`}>{mark}</td>
        })}</tr>)}</tbody></table></div>
    </section>
  </div>
}
