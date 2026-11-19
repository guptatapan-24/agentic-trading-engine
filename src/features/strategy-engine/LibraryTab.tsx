import {useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {ErrorState, Skeleton} from '../../components/ui'
import {control, engineQueries} from './queries'
import {CheckRows, FitBadge, ModeTag, REGIME_LABEL, STAGE_LABEL, inr, value, when} from './shared'

const MODES = ['OFF', 'SHADOW', 'AUTO'] as const

export function LibraryTab({selected, onSelect}: {selected: string | null; onSelect: (id: string) => void}) {
  const q = useQuery(engineQueries.strategies())
  const [family, setFamily] = useState('ALL')
  const queryClient = useQueryClient()
  const setMode = useMutation({
    mutationFn: ({id, mode}: {id: string; mode: string}) => control('control/strategy/', {id, mode}),
    onSuccess: () => void queryClient.invalidateQueries({queryKey: ['strategy-engine']}),
  })
  if (q.isLoading) return <Skeleton lines={8} height={420} />
  if (q.error || !q.data) return <ErrorState title="Strategy library unavailable" error={q.error} onRetry={() => void q.refetch()} />
  const {families, strategies} = q.data
  const current = strategies.find((s) => s.id === selected) || strategies[0]
  const shown = strategies.filter((s) => family === 'ALL' || s.family === family)

  return <div className="se-library">
    <section className="panel se-section">
      <select aria-label="Family" value={family} onChange={(e) => setFamily(e.target.value)}>
        <option value="ALL">All five families</option>{Object.entries(families).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
      {Object.entries(families).filter(([k]) => family === 'ALL' || k === family).map(([fk, fl]) => <div key={fk}>
        <h3>{fl}</h3>
        {shown.filter((s) => s.family === fk).map((s) => <button key={s.id} className={`se-strategy-row ${current.id === s.id ? 'active' : ''}`} onClick={() => onSelect(s.id)}>
          <div><b>{s.name}</b><small>{s.instrument} · {s.defined_risk ? 'defined risk' : 'open-ended risk'} · mode <ModeTag mode={s.mode} /> · best: {s.best_stage ? STAGE_LABEL[s.best_stage] : '—'}</small></div>
          <FitBadge fit={s.last.regime_fit?.fit} /></button>)}
      </div>)}
    </section>

    <section className="panel se-section se-detail">
      <span className="se-eyebrow">{current.family_label} · {current.instrument}</span>
      <h2>{current.name}</h2>
      <div className="se-segment">{MODES.map((m) => <button key={m} className={current.mode === m ? 'active' : ''} disabled={setMode.isPending}
        onClick={() => setMode.mutate({id: current.id, mode: m})}>{m}</button>)}
        <span className="se-muted">{current.mode === 'AUTO' ? 'Executed automatically when every condition passes and execution is enabled.'
          : current.mode === 'SHADOW' ? 'Evaluated and logged, never executed.' : 'Not evaluated (except as an input to the RPS selector).'}</span></div>
      {setMode.error && <div className="se-note se-note-critical">{(setMode.error as Error).message}</div>}
      {current.last.peer_only && <div className="se-note">This strategy is OFF but still evaluated as an input to the RPS Options Auto Selector. It is never executed.</div>}
      <p className="se-logic">{current.logic}</p>
      <h3>Suitable regimes</h3>
      <div className="se-row">{current.suitable.map((r) => <span key={r} className="se-badge se-tone-positive"><span />{REGIME_LABEL(r)}</span>)}
        {current.conditional.map((r) => <span key={r} className="se-badge se-tone-warning"><span />{REGIME_LABEL(r)} (conditional)</span>)}</div>
      <div className="se-two">
        <div><h3>Supports entry</h3><p>{current.supports}</p></div>
        <div><h3>Invalidates</h3><p>{current.invalidates}</p></div>
        <div><h3>Risk</h3><p>{current.risk}</p></div>
        <div><h3>Data required</h3><p className="se-mono">{current.data.join(', ')}</p></div>
      </div>
      <details open><summary>{current.parameters.length} strategy-specific parameters</summary>
        <table className="se-table"><thead><tr><th>Parameter</th><th>Value</th><th>Status</th><th>Source</th></tr></thead>
          <tbody>{current.parameters.map((p) => <tr key={p.name}><td className="se-mono">{p.name}</td><td className="se-mono">{value(p.value)}{p.unit ? ` ${p.unit}` : ''}</td>
            <td><span className="se-mode">{p.status}</span></td><td className="se-sub">{p.source}</td></tr>)}</tbody></table>
        {!current.parameters.length && <p className="se-muted">Uses the shared registry values (Config on the Execution tab and the board rules).</p>}
      </details>
      <details><summary>Latest signal checks ({current.signal_checks.length})</summary><CheckRows checks={current.signal_checks} /></details>
      <h3>Latest explanation</h3>
      <p>{current.last.explanation || 'Not evaluated yet'}</p>
      {!!current.last.missing_inputs?.length && <div className="se-note se-note-warning">Missing inputs: {current.last.missing_inputs.join('; ')}</div>}
      <h3>Recent positions</h3>
      {!current.positions.length ? <p className="se-muted">No positions opened by this strategy.</p> :
        <table className="se-table"><thead><tr><th>Position</th><th>Status</th><th>Mode</th><th>Opened</th><th>Closed</th><th>Realised P&amp;L</th></tr></thead>
          <tbody>{current.positions.map((p) => <tr key={p.position_id}><td className="se-mono">{p.position_id}</td><td>{p.status}</td><td><ModeTag mode={p.mode} /></td>
            <td>{when(p.opened_at)}</td><td>{when(p.closed_at)}</td><td className="se-mono">{inr(p.realised_pnl)}</td></tr>)}</tbody></table>}
    </section>
  </div>
}
