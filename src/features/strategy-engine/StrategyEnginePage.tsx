import {useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {useSearchParams} from 'react-router-dom'
import {ErrorState, Skeleton} from '../../components/ui'
import {CompareTab} from './CompareTab'
import {ExecutionTab} from './ExecutionTab'
import {LibraryTab} from './LibraryTab'
import {OpportunitiesTab} from './OpportunitiesTab'
import {OverviewTab} from './OverviewTab'
import {PortfolioTab} from './PortfolioTab'
import {RegimeTab} from './RegimeTab'
import {control, engineQueries} from './queries'
import {when} from './shared'
import './strategyEngine.css'

const TABS = [
  {key: 'overview', label: 'Market Overview'}, {key: 'library', label: 'Strategy Library'}, {key: 'regime', label: 'Regime Analysis'},
  {key: 'opps', label: 'Opportunities'}, {key: 'compare', label: 'Compare'}, {key: 'exec', label: 'Execution & Decisions'},
  {key: 'portfolio', label: 'Portfolio & History'},
] as const
type TabKey = typeof TABS[number]['key']

export function StrategyEnginePage() {
  const [params, setParams] = useSearchParams()
  const tab = (TABS.find((t) => t.key === params.get('tab'))?.key ?? 'overview') as TabKey
  const compare = (params.get('cmp') || '').split(',').filter(Boolean).slice(0, 3)
  const [library, setLibrary] = useState<string | null>(null)
  const [connectOpen, setConnectOpen] = useState(false)
  const queryClient = useQueryClient()
  const status = useQuery(engineQueries.status())
  const run = useQuery(engineQueries.run())

  const setTab = (key: TabKey) => { const p = new URLSearchParams(params); p.set('tab', key); setParams(p, {replace: true}) }
  const setCompare = (ids: string[]) => { const p = new URLSearchParams(params); if (ids.length) p.set('cmp', ids.join(',')); else p.delete('cmp'); setParams(p, {replace: true}) }
  const toggleCompare = (id: string) => setCompare(compare.includes(id) ? compare.filter((x) => x !== id) : compare.length >= 3 ? compare : [...compare, id])
  const refresh = () => { void queryClient.invalidateQueries({queryKey: ['strategy-engine']}) }

  const evaluate = useMutation({mutationFn: () => control('evaluate/'), onSuccess: () => setTimeout(refresh, 4000)})

  const s = status.data
  const r = run.data
  const nOpps = r ? Object.values(r.strategies).reduce((n, x) => n + x.opportunities.length, 0) : 0
  const red = (s?.alerts || []).filter((a) => a.level === 'RED')
  const amber = (s?.alerts || []).filter((a) => a.level === 'AMBER')

  return <div className="se-page">
    <header className="se-topbar panel">
      <div className="se-title"><span>Finflock / Trading</span><h1>Strategy Engine</h1></div>
      <div className="se-chips">
        {s ? <>
          <span className={`se-chip ${s.ibkr.connected ? 'se-tone-positive' : 'se-tone-critical'}`}><span />
            {s.ibkr.connected ? `IBKR CONNECTED · ${s.ibkr.account || '—'} · ${s.ibkr.paper_account ? 'PAPER' : 'LIVE'}` : 'IBKR DISCONNECTED'}</span>
          <span className={`se-chip ${s.execution_mode === 'DISABLED' ? 'se-tone-neutral' : s.execution_mode === 'LIVE' ? 'se-tone-critical' : 'se-tone-accent'}`}><span />EXECUTION {s.execution_mode}</span>
          <span className={`se-chip ${s.kill_switch ? 'se-tone-critical' : 'se-tone-neutral'}`}><span />KILL SWITCH {s.kill_switch ? 'ON' : 'OFF'}</span>
          {s.pause_exits && <span className="se-chip se-tone-critical"><span />EXITS PAUSED</span>}
          <span className="se-chip se-tone-neutral">{s.last_run ? `Evaluated ${when(s.last_run.as_of)}` : 'Not evaluated yet'}</span>
        </> : <span className="se-chip se-tone-neutral">Loading status…</span>}
      </div>
      <div className="se-actions">
        <button className="button-secondary" onClick={() => setConnectOpen(true)}>Connect IBKR</button>
        <button className="button-primary" disabled={evaluate.isPending} onClick={() => evaluate.mutate()}>{evaluate.isPending ? 'Queued…' : 'Evaluate now'}</button>
      </div>
    </header>

    {s && !s.ibkr.connected && <div className="se-note se-note-critical"><b>IBKR is not connected.</b> No market, account or order data is available, so nothing is evaluated or traded. {s.ibkr.last_error}</div>}
    {s && s.requested_mode !== 'DISABLED' && s.execution_mode === 'DISABLED' && <div className="se-note se-note-warning"><b>Requested mode {s.requested_mode} is not active</b> ({s.requested_mode_source}): {s.execution_mode_problems.join('; ')}</div>}
    {red.map((a) => <div key={a.key} className="se-note se-note-critical"><b>{a.message}</b> <span className="se-muted">since {when(a.first_at)} · {a.count}×</span></div>)}
    {amber.map((a) => <div key={a.key} className="se-note se-note-warning">{a.message} <span className="se-muted">since {when(a.first_at)}</span></div>)}
    {s?.scheduler.last_error && <div className="se-note se-note-warning">Last engine error: {s.scheduler.last_error}</div>}
    {evaluate.isSuccess && <div className="se-note">Evaluation queued in the engine worker; the board refreshes when it finishes (about a minute while option quotes load).</div>}
    {evaluate.error && <div className="se-note se-note-critical">{(evaluate.error as Error).message}</div>}

    <nav className="tabs panel se-tabs" role="tablist">{TABS.map((t) => <button key={t.key} role="tab" aria-selected={tab === t.key}
      className={tab === t.key ? 'active' : ''} onClick={() => setTab(t.key)}>{t.label}
      {t.key === 'library' && <span className="se-count">{s?.strategies_registered ?? 14}</span>}
      {t.key === 'opps' && <span className="se-count">{nOpps}</span>}
      {t.key === 'compare' && <span className="se-count">{compare.length}</span>}</button>)}</nav>

    {(status.isLoading || run.isLoading) && <Skeleton lines={8} height={420} />}
    {status.error && <ErrorState title="Strategy Engine unavailable" error={status.error} onRetry={() => void status.refetch()} />}
    {s && tab === 'overview' && <OverviewTab status={s} run={r ?? null} onOpenStrategy={(id) => { setLibrary(id); setTab('library') }} />}
    {s && tab === 'library' && <LibraryTab selected={library} onSelect={setLibrary} />}
    {s && tab === 'regime' && <RegimeTab />}
    {s && tab === 'opps' && <OpportunitiesTab run={r ?? null} compare={compare} onToggleCompare={toggleCompare} />}
    {s && tab === 'compare' && <CompareTab run={r ?? null} ids={compare} onClear={() => setCompare([])} />}
    {s && tab === 'exec' && <ExecutionTab status={s} onChanged={refresh} />}
    {s && tab === 'portfolio' && <PortfolioTab />}
    <p className="se-muted se-foot">Engine {s?.engine_version ?? '2.0.0'} · {s?.strategies_registered ?? 14} strategies · rollout stage {s?.rollout_stage ?? '—'} ·
      scheduler {s?.scheduler.running ? 'running' : 'stopped'} · {s?.data_policy}</p>
    {connectOpen && <ConnectDialog onClose={() => setConnectOpen(false)} onDone={() => { setConnectOpen(false); setTimeout(refresh, 3000) }} />}
  </div>
}

function ConnectDialog({onClose, onDone}: {onClose: () => void; onDone: () => void}) {
  const sessions = useQuery(engineQueries.sessions())
  const [chosen, setChosen] = useState<string>('')
  const connect = useMutation({mutationFn: () => control('ibkr/connect/', chosen ? {session_id: chosen} : {}), onSuccess: onDone})
  return <div className="dialog-layer" role="presentation">
    <div className="confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="se-connect-title">
      <header><div><h2 id="se-connect-title">Connect IBKR</h2>
        <p>The engine requests its own data through an existing IBKR gateway session. It never logs in or restarts the gateway; do that on the Broker Sessions page.</p></div></header>
      {sessions.isLoading && <Skeleton lines={3} />}
      {sessions.data && <div className="se-session-list">
        <label><input type="radio" name="se-session" checked={chosen === ''} onChange={() => setChosen('')} /> Automatic (the only connected session with commands enabled){!sessions.data.selected && ' · current'}</label>
        {sessions.data.sessions.map((x) => <label key={x.id}><input type="radio" name="se-session" checked={chosen === x.id} onChange={() => setChosen(x.id)} />
          {' '}{x.name} · {x.mode} · {x.status} · data {x.market_data_type}{x.commands_enabled ? '' : ' · commands disabled'}{sessions.data!.selected === x.id && ' · current'}</label>)}
        {!sessions.data.sessions.length && <p className="se-muted">No IBKR gateway session exists. Create one on the Broker Sessions page.</p>}
      </div>}
      {connect.error && <div className="se-note se-note-critical">{(connect.error as Error).message}</div>}
      <footer><button type="button" className="button-secondary" onClick={onClose}>Close</button>
        <button className="button-primary" disabled={connect.isPending} onClick={() => connect.mutate()}>{connect.isPending ? 'Connecting…' : 'Use this session'}</button></footer>
    </div>
  </div>
}
