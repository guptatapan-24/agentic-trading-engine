import type {EngineStatus, Run} from './types'
import {FitBadge, REGIME_LABEL, STAGES, STAGE_LABEL, StageBadge, when} from './shared'

export function OverviewTab({status, run, onOpenStrategy}: {status: EngineStatus; run: Run | null; onOpenStrategy: (id: string) => void}) {
  const reg = run?.regime
  const counts: Record<string, number> = {}
  Object.values(run?.strategies || {}).forEach((s) => s.opportunities.forEach((o) => { counts[o.stage] = (counts[o.stage] || 0) + 1 }))
  const relevant = Object.values(run?.strategies || {}).filter((s) => s.regime_fit && s.regime_fit.fit !== 'UNSUITABLE')
  const inputs = Object.entries(run?.inputs || {})
  const gates = run ? run.execution.entry_gates : status.entry_gates

  return <div className="se-grid-main">
    <section className="panel se-section se-regime">
      <h3>Market regime · NIFTY{reg ? ` · ${when(reg.as_of)}` : ''}</h3>
      {!reg && <p className="se-muted">No evaluation yet. The scheduler evaluates every five minutes during the session, or press Evaluate now.</p>}
      {reg && <>
        <div className={`se-regime-label se-regime-${reg.confirmed}`}>{REGIME_LABEL(reg.confirmed)}</div>
        <div className="se-row">
          <span className="se-badge se-tone-accent"><span />Confidence {Math.round(reg.confidence * 100)}%</span>
          <span className="se-badge se-tone-neutral"><span />Volatility {reg.vol_state ?? '—'}</span>
          {reg.observed !== reg.confirmed && !reg.data_uncertain && <span className="se-badge se-tone-warning"><span />Observed {REGIME_LABEL(reg.observed)}</span>}
        </div>
        <div className="se-confidence"><span style={{width: `${Math.round(reg.confidence * 100)}%`}} /></div>
        {reg.pending_regime && <p className="se-note se-note-warning">Pending change to {REGIME_LABEL(reg.pending_regime)} ({reg.pending_count}/{reg.confirmation_needed} confirmations). Only scheduled in-session cycles count.</p>}
        <h3>Evidence</h3>
        <ul className="se-list">{reg.evidence.map((e, i) => <li key={i}>{e}</li>)}</ul>
        {reg.conflicts.length > 0 && <><h3>Conflicts (each lowers confidence by 10 points)</h3><ul className="se-list se-conflicts">{reg.conflicts.map((c, i) => <li key={i}>{c}</li>)}</ul></>}
      </>}
    </section>

    <section className="panel se-section">
      <h3>Data connection &amp; freshness</h3>
      {!inputs.length && <p className="se-muted">No inputs recorded yet.</p>}
      <ul className="se-inputs">{inputs.map(([k, v]) => <li key={k}><span className={`se-dot ${v.available ? 'ok' : 'bad'}`} />
        <div><b>{v.name}</b><small>{v.available ? (v.source || 'IBKR') : v.note || 'unavailable'}</small></div>
        <span className="se-mono">{v.available ? when(v.as_of) : 'unavailable'}</span></li>)}</ul>
    </section>

    <section className="panel se-section se-span-2">
      <h3>Strategies relevant to {REGIME_LABEL(reg?.confirmed)}</h3>
      <p className="se-muted">Regime fit is the first filter only; each strategy's own signal, data, risk and capital checks still decide.</p>
      {!relevant.length && <p className="se-muted">{run?.connected ? 'No strategy is suitable or conditional in this regime.' : 'IBKR disconnected: nothing evaluated.'}</p>}
      <div className="se-cards">{relevant.map((s) => <button key={s.id} className="se-card" onClick={() => onOpenStrategy(s.id)}>
        <header><b>{s.name}</b><FitBadge fit={s.regime_fit.fit} /></header><p>{s.explanation || s.regime_fit.reason}</p></button>)}</div>
    </section>

    <section className="panel se-section">
      <h3>Opportunity landscape</h3>
      <ul className="se-landscape">{[...STAGES].reverse().filter((x) => !['UNSUITABLE', 'NO_SIGNAL'].includes(x)).map((st) =>
        <li key={st}><StageBadge stage={st} /><span className="se-mono">{counts[st] || 0}</span></li>)}</ul>
      <h3>Entry gates</h3>
      {gates.length === 0 ? <p className="se-gate-open"><span className="se-dot ok" />All entry gates open</p>
        : <ul className="se-gates">{gates.map((g) => <li key={g}><span className="se-dot bad" />{g}</li>)}</ul>}
      <p className="se-muted">{STAGE_LABEL.EXECUTION_ELIGIBLE} candidates are sent automatically only when a strategy is on AUTO and execution is PAPER or LIVE.</p>
    </section>
  </div>
}
