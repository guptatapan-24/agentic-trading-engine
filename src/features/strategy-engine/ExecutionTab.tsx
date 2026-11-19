import {useState} from 'react'
import {useMutation, useQuery} from '@tanstack/react-query'
import {ErrorState, Skeleton} from '../../components/ui'
import {control, engineQueries} from './queries'
import type {EngineStatus} from './types'
import {ModeTag, num, when} from './shared'

const OUTCOMES = ['', 'SUBMITTED', 'SKIPPED', 'UNCERTAIN', 'EXIT_SUBMITTED', 'EXIT_DUE_NOT_SENT', 'EXIT_DUE_NO_QUOTES', 'THESIS_BREAK_INFO',
  'STOP', 'PASS', 'UNSUITABLE', 'UNAVAILABLE', 'NO_SIGNAL', 'DISABLED', 'ERROR', 'KILL_SWITCH', 'STRATEGY_MODE', 'EXECUTION_MODE', 'FLATTEN', 'CANCEL_ALL']

const BEHAVIOUR: [string, string][] = [
  ['Execution mode', 'DISABLED (default) → PAPER (needs a DU paper account on a paper gateway session that accepts orders) → LIVE (also needs FINFLOCK_ALLOW_LIVE=YES and a recorded paper lifecycle verification). If the requested mode cannot activate, an amber banner says why.'],
  ['Kill switch', 'Stops all new entries immediately. Exits and reconciliation continue.'],
  ['Per-strategy mode', 'OFF / SHADOW / AUTO, set in the Strategy Library. SHADOW is the default.'],
  ['Cancel all / Emergency flatten', 'Cancels every working engine order. Flatten also closes every open engine position with market orders and turns the kill switch on. It requires typing FLATTEN.'],
  ['Pause exits', 'A separate, confirmed control. While on, due exits are not sent and every one raises a red alert. Setting the mode to DISABLED does not stop exits.'],
  ['Before each order', 'Re-quotes every leg (max 15 s old, spread ≤ 5%), refuses a price worse than evaluated, runs an IBKR what-if margin check (≤ available funds and ≤ 40% of NLV), then sends one combo limit order with an idempotent reference so a duplicate is refused.'],
  ['After submission', 'Tracks fills, partial fills, rejections and cancels. An unfilled order is cancelled after 60 s. If IBKR does not acknowledge, the state is UNCERTAIN and new entries are blocked until it is reconciled.'],
  ['Exits (automatic)', 'Credit structures: the terminal’s existing exit gate (50% of max-loss stop, expiry-day exit 14:45, profit locks and giveback guard, stale-quote emergency exit). Calendar, straddle and futures: the analysts’ rules (profit target, loss limit, time exit, thesis break, stops, channel / reverse-cross / RSI / momentum exits, futures roll). Exit orders are market orders.'],
  ['Decision log', 'Every step is recorded with time, strategy, stage, outcome, reason and who triggered a control.'],
]

export function ExecutionTab({status, onChanged}: {status: EngineStatus; onChanged: () => void}) {
  const [outcome, setOutcome] = useState('')
  const [mode, setMode] = useState(status.requested_mode)
  const [typed, setTyped] = useState<{kind: 'flatten' | 'pause' | null; text: string}>({kind: null, text: ''})
  const q = useQuery(engineQueries.execution(outcome))
  const act = useMutation({mutationFn: ({path, body}: {path: string; body?: Record<string, unknown>}) => control(path, body), onSuccess: () => { setTyped({kind: null, text: ''}); onChanged() }})
  const busy = act.isPending

  return <div className="se-exec">
    <section className="panel se-section">
      <h3>Automatic execution</h3>
      <p className="se-muted">Trades that pass every condition are submitted to IBKR without manual approval. These controls stop or limit that.</p>
      <div className="se-tiles">
        <div><span>Effective mode</span><strong>{status.execution_mode}</strong></div>
        <div><span>Requested</span><strong>{status.requested_mode}</strong><small>{status.requested_mode_source}</small></div>
        <div><span>Paper lifecycle verified</span><strong>{status.paper_lifecycle_verified ? 'yes' : 'no'}</strong><small>{status.paper_lifecycle_verified ? when(status.paper_lifecycle_verified.at) : 'run verify-paper'}</small></div>
        <div><span>Rollout stage</span><strong>{status.rollout_stage}</strong></div>
      </div>
      <div className="se-row">
        <button className={status.kill_switch ? 'button-secondary' : 'button-danger'} disabled={busy}
          onClick={() => act.mutate({path: 'control/kill-switch/', body: {on: !status.kill_switch}})}>{status.kill_switch ? 'Kill switch: allow new entries' : 'Kill switch: stop new entries'}</button>
        <select aria-label="Execution mode" value={mode} onChange={(e) => setMode(e.target.value)}><option>DISABLED</option><option>PAPER</option><option>LIVE</option></select>
        <button className="button-secondary" disabled={busy} onClick={() => act.mutate({path: 'control/execution-mode/', body: {mode}})}>Request mode</button>
        <select aria-label="Rollout stage" value={status.rollout_stage} onChange={(e) => act.mutate({path: 'control/rollout-stage/', body: {stage: Number(e.target.value)}})}>
          {[0, 1, 2, 3].map((x) => <option key={x} value={x}>Stage {x}</option>)}</select>
        <button className="button-secondary" disabled={busy} onClick={() => act.mutate({path: 'control/scheduler/', body: {on: !status.scheduler.running}})}>
          Scheduler: {status.scheduler.running ? 'stop' : 'start'}</button>
      </div>
      <div className="se-row">
        <button className="button-secondary" disabled={busy} onClick={() => act.mutate({path: 'control/cancel-all/'})}>Cancel all working orders</button>
        <button className="button-danger" disabled={busy} onClick={() => setTyped({kind: 'flatten', text: ''})}>Emergency flatten</button>
        <button className="button-secondary" disabled={busy} onClick={() => status.pause_exits
          ? act.mutate({path: 'control/pause-exits/', body: {on: false}}) : setTyped({kind: 'pause', text: ''})}>{status.pause_exits ? 'Resume automatic exits' : 'Pause exits'}</button>
      </div>
      {typed.kind && <div className="se-note se-note-critical se-typed">
        <b>{typed.kind === 'flatten' ? 'Close every open engine position with market orders and turn the kill switch on.' : 'Stop sending automatic exits. Every due exit will raise a red alert.'}</b>
        <label>Type {typed.kind === 'flatten' ? 'FLATTEN' : 'PAUSE EXITS'} to confirm <input value={typed.text} onChange={(e) => setTyped({...typed, text: e.target.value})} autoFocus /></label>
        <div className="se-row"><button className="button-secondary" onClick={() => setTyped({kind: null, text: ''})}>Go back</button>
          <button className="button-danger" disabled={busy || typed.text !== (typed.kind === 'flatten' ? 'FLATTEN' : 'PAUSE EXITS')}
            onClick={() => typed.kind === 'flatten' ? act.mutate({path: 'control/flatten/', body: {confirm: 'FLATTEN'}})
              : act.mutate({path: 'control/pause-exits/', body: {on: true, confirm: 'PAUSE EXITS'}})}>Confirm</button></div></div>}
      {act.error && <div className="se-note se-note-critical">{(act.error as Error).message}</div>}
      <h3>Entry gates right now</h3>
      {status.entry_gates.length === 0 ? <p className="se-gate-open"><span className="se-dot ok" />Entries allowed</p>
        : <ul className="se-gates">{status.entry_gates.map((g) => <li key={g}><span className="se-dot bad" />{g}</li>)}</ul>}
      <p className="se-muted">Access: every terminal user can use these controls (desk decision). Each action is recorded in the decision log with the user name, or UNKNOWN when the request carries no login.</p>
    </section>

    {q.isLoading && <Skeleton lines={6} />}
    {q.error && <ErrorState title="Execution data unavailable" error={q.error} onRetry={() => void q.refetch()} />}
    {q.data && <>
      <section className="panel se-section">
        <h3>Orders</h3>
        {!q.data.orders.length ? <p className="se-muted">No engine orders yet.</p> :
          <div className="se-scroll"><table className="se-table"><thead><tr><th>Time</th><th>Ref</th><th>Purpose</th><th>Mode</th><th>Type</th><th>Status</th><th>Limit</th><th>Filled</th><th>Detail</th></tr></thead>
            <tbody>{q.data.orders.map((o) => <tr key={o.order_ref}><td>{when(o.ts)}</td><td className="se-mono">{o.order_ref}</td><td>{o.purpose}</td><td><ModeTag mode={o.mode} /></td>
              <td>{o.order_type}</td><td>{o.status}</td><td className="se-mono">{num(o.limit_price)}</td><td className="se-mono">{num(o.filled, 0)} / {num(o.quantity, 0)}</td>
              <td className="se-sub">{o.detail}</td></tr>)}</tbody></table></div>}
      </section>
      <section className="panel se-section">
        <h3>Fills</h3>
        {!q.data.fills.length ? <p className="se-muted">No fills yet.</p> :
          <table className="se-table"><thead><tr><th>Time</th><th>Ref</th><th>Symbol</th><th>Side</th><th>Qty</th><th>Price</th><th>Commission</th></tr></thead>
            <tbody>{q.data.fills.map((f) => <tr key={f.exec_id}><td>{when(f.ts)}</td><td className="se-mono">{f.order_ref}</td><td>{f.symbol}</td><td>{f.side}</td>
              <td className="se-mono">{num(f.quantity, 0)}</td><td className="se-mono">{num(f.price)}</td><td className="se-mono">{f.commission == null ? 'pending' : num(f.commission)}</td></tr>)}</tbody></table>}
      </section>
      <section className="panel se-section">
        <div className="se-row"><h3>Decision log</h3><span className="se-muted">regime → strategy → candidate → checks → execution → management</span>
          <select aria-label="Outcome filter" value={outcome} onChange={(e) => setOutcome(e.target.value)}>{OUTCOMES.map((x) => <option key={x} value={x}>{x || 'All outcomes'}</option>)}</select></div>
        {!q.data.decisions.length ? <p className="se-muted">Nothing logged yet.</p> :
          <div className="se-scroll se-log"><table className="se-table"><thead><tr><th>Time</th><th>Strategy</th><th>Stage</th><th>Outcome</th><th>Reason</th><th>By</th></tr></thead>
            <tbody>{q.data.decisions.map((d, i) => <tr key={i}><td>{when(d.ts)}</td><td>{d.strategy || '—'}</td><td>{d.stage}</td><td>{d.outcome}</td><td className="se-sub">{d.reason}</td><td>{d.actor || '—'}</td></tr>)}</tbody></table></div>}
      </section>
    </>}

    <section className="panel se-section">
      <h3>How automatic execution behaves</h3>
      <table className="se-table"><tbody>{BEHAVIOUR.map(([k, v]) => <tr key={k}><td><b>{k}</b></td><td>{v}</td></tr>)}</tbody></table>
    </section>
  </div>
}
