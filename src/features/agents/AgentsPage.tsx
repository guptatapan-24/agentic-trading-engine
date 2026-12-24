import {useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {Check, OctagonX, Play, Unlock, X} from 'lucide-react'
import {DataTable, EmptyState, ErrorState, PageHeader, Skeleton, StatusBadge, TerminalMetric, TerminalPanel, formatDateTime} from '../../components/ui'
import type {StatusTone} from '../../components/ui/StatusBadge'
import {agentQueries, decideAction, relabelOutcome, releaseBrake, runAgentNow, setAgentMode, stopAllAgents} from './queries'
import type {AgentAction, AgentMode, AgentRow, AgentRunRow, AgentSituationRow, MarketPhase, Outcome} from './types'
import './agents.css'

const MODES: {value: AgentMode; label: string; help: string}[] = [
  {value: 'OFF', label: 'Off', help: 'Does nothing'},
  {value: 'OBSERVE', label: 'Observe', help: 'Decides and records what it would do, never acts'},
  {value: 'PROPOSE', label: 'Propose', help: 'Every action waits for an approver'},
  {value: 'AUTO', label: 'Auto', help: 'Low and medium risk actions run at once; high risk ones wait for an approver'},
]

const AGENT_HELP: Record<string, string> = {
  coordinator: 'Pre-open check, close check and the daily report. Groups serious findings from several agents into one incident and decides the response.',
  operations: 'Watches broker sessions, market data, blocked orders and reconciliation. Re-sends a lost Kite token; tells a person when only a person can fix it (Zerodha login).',
  execution: 'Works strategy and rebalance limit orders during the session: re-prices toward the touch inside the slippage cap, then cancels. Never touches a person\'s own order.',
  risk: 'Acts on open trades going wrong: flattens at 90% of max loss, stops a portfolio past its daily loss limit, decides on high live alerts and on events ahead. Flatten and kill switch wait for a person unless allowed.',
  strategy_manager: 'Pauses a strategy when the edge monitor shows decay, proposes switching it back on when the edge returns, and sends parameter suggestions to Research before proposing to apply them.',
  trader: 'Places orders through the manual-order checks, marked as agent orders. Closes stray positions on request and runs a small paper-only stock book with code-set size and stops.',
  research: 'Runs backtests, never trades: tests a suggested setting against the current one in-sample and out-of-sample, and reports pass or fail by fixed rules.',
}

const PHASES: Record<MarketPhase, string> = {PRE_OPEN: 'Pre-open', SESSION: 'Market open', POST_CLOSE: 'After close', NIGHT: 'Closed'}
const OUTCOMES: Outcome[] = ['HELPED', 'NO_EFFECT', 'HURT', 'TOO_EARLY']

export const riskTone = (level: string): StatusTone => (level === 'CRITICAL' || level === 'HIGH' ? 'critical' : level === 'MEDIUM' ? 'warning' : 'neutral')
export const outcomeTone = (outcome: string): StatusTone => (outcome === 'HELPED' ? 'positive' : outcome === 'HURT' ? 'critical' : outcome === 'PENDING' ? 'info' : 'neutral')
export const pathLabel: Record<string, string> = {PLAYBOOK: 'Playbook', AI: 'Model', RULES: 'Rules', SKIPPED: 'Waiting for the model', RECORDED: 'Recorded'}
const label = (value: string) => value.replaceAll('_', ' ')

export function everyLabel(seconds: number | null) {
  if (!seconds) return 'only when woken'
  return seconds < 120 ? `every ${seconds} s` : `every ${Math.round(seconds / 60)} min`
}

function AgentCard({agent, canApprove}: {agent: AgentRow; canApprove: boolean}) {
  const client = useQueryClient()
  const refresh = () => client.invalidateQueries({queryKey: ['agents']})
  const mode = useMutation({mutationFn: (value: AgentMode) => setAgentMode(agent.name, value), onSuccess: refresh})
  const run = useMutation({mutationFn: () => runAgentNow(agent.name), onSuccess: refresh})
  const brake = useMutation({mutationFn: () => releaseBrake(agent.name), onSuccess: refresh})
  const busy = mode.isPending || run.isPending || brake.isPending
  return <article className="agent-card" aria-label={agent.title}>
    <header>
      <h3>{agent.title}</h3>
      <StatusBadge status={agent.status} tone={agent.status === 'RUNNING' || agent.status === 'QUEUED' ? 'info' : agent.status === 'IDLE' ? 'positive' : agent.status === 'BRAKED' || agent.status === 'ERROR' ? 'critical' : undefined} />
    </header>
    <p className="agent-help">{AGENT_HELP[agent.name]}</p>
    <div className="agent-mode" role="radiogroup" aria-label={`${agent.title} mode`}>
      {MODES.map((item) => <button key={item.value} type="button" role="radio" aria-checked={agent.mode === item.value}
        className={agent.mode === item.value ? 'active' : ''} title={item.help} disabled={busy || !canApprove}
        onClick={() => agent.mode !== item.value && mode.mutate(item.value)}>{item.label}</button>)}
    </div>
    <dl className="agent-facts">
      <div><dt>Last run</dt><dd>{agent.last_run_at ? formatDateTime(agent.last_run_at) : 'not yet'}</dd></div>
      <div><dt>Runs now</dt><dd>{everyLabel(agent.interval_seconds)}, and on events</dd></div>
      <div><dt>Open situations</dt><dd>{agent.open_situations}</dd></div>
      <div><dt>Waiting approval</dt><dd>{agent.pending_actions}</dd></div>
    </dl>
    {agent.last_error && <p className="agent-error">Last error: {agent.last_error}</p>}
    {agent.restart_count > 0 && <small className="agent-muted">Restarted {agent.restart_count} times by the supervisor</small>}
    <div className="agent-card-actions">
      <button type="button" className="button-secondary" disabled={busy || agent.mode === 'OFF' || !canApprove} onClick={() => run.mutate()}><Play aria-hidden="true" />Run now</button>
      {agent.status === 'BRAKED' && <button type="button" className="button-secondary" disabled={busy || !canApprove} onClick={() => brake.mutate()}><Unlock aria-hidden="true" />Release brake</button>}
    </div>
    {(mode.error || run.error || brake.error) && <ErrorState compact error={mode.error || run.error || brake.error} />}
  </article>
}

export function ApprovalList({actions, canApprove}: {actions: AgentAction[]; canApprove: boolean}) {
  const client = useQueryClient()
  const [notes, setNotes] = useState<Record<number, string>>({})
  const decide = useMutation({
    mutationFn: ({id, decision}: {id: number; decision: 'approve' | 'reject'}) => decideAction(id, decision, notes[id] ?? ''),
    onSuccess: () => client.invalidateQueries({queryKey: ['agents']}),
  })
  if (!actions.length) return <EmptyState title="Nothing waiting for approval" description="Actions from agents in Propose mode, and high risk actions in any mode, appear here." />
  return <ul className="agent-approvals">
    {actions.map((action) => <li key={action.id}>
      <div className="agent-approval-head">
        <StatusBadge status={action.risk_level} tone={riskTone(action.risk_level)} />
        <strong>{label(action.tool)}</strong> <span>{action.target}</span>
        <small className="agent-muted">from {action.agent}, {formatDateTime(action.created_at)}{action.expires_at ? `, expires ${formatDateTime(action.expires_at)}` : ''}</small>
      </div>
      <p>{action.reason || 'No reason given.'}</p>
      {canApprove ? <div className="agent-approval-actions">
        <input aria-label={`Note for action ${action.id}`} placeholder="Note (optional)" value={notes[action.id] ?? ''}
          onChange={(event) => setNotes({...notes, [action.id]: event.target.value})} />
        <button type="button" className="button-primary" disabled={decide.isPending} onClick={() => decide.mutate({id: action.id, decision: 'approve'})}><Check aria-hidden="true" />Approve</button>
        <button type="button" className="button-secondary" disabled={decide.isPending} onClick={() => decide.mutate({id: action.id, decision: 'reject'})}><X aria-hidden="true" />Reject</button>
      </div> : <small className="agent-muted">Only an agent approver can decide this.</small>}
    </li>)}
    {decide.error && <ErrorState compact error={decide.error} />}
  </ul>
}

export function NeedsPerson({rows}: {rows: AgentSituationRow[]}) {
  if (!rows.length) return <EmptyState title="Nothing needs a person" description="Agents list here what only a person can do, such as the Zerodha login or an order stuck at the broker." />
  return <ul className="agent-people">{rows.map((row) => <li key={row.id}>
    <StatusBadge status={row.severity} tone={riskTone(row.severity)} />
    <span className="agent-people-title">{row.title}</span>
    <small className="agent-muted">{row.agent} · since {formatDateTime(row.first_seen)}</small>
  </li>)}</ul>
}

function RunDetail({id}: {id: number}) {
  const run = useQuery(agentQueries.run(id))
  if (run.isLoading) return <Skeleton lines={3} />
  if (run.error || !run.data) return <ErrorState compact error={run.error} />
  return <div className="agent-run-detail">
    {run.data.decision && <p className="agent-decision">{run.data.decision}</p>}
    {(run.data.steps ?? []).length > 0 && <ol className="agent-steps">{(run.data.steps ?? []).map((step, index) =>
      <li key={index}><code>{step.tool}</code> <small>{JSON.stringify(step.arguments)}</small></li>)}</ol>}
    {(run.data.actions ?? []).map((action) => <p key={action.id}><StatusBadge status={action.status} /> {label(action.tool)} on {action.target}{action.blocked_reason ? ` (${action.blocked_reason})` : ''}</p>)}
    {run.data.llm_calls > 0 && <small className="agent-muted">{run.data.llm_calls} model calls, ${run.data.cost_usd.toFixed(4)}</small>}
  </div>
}

function RunList({runs}: {runs: AgentRunRow[]}) {
  const [open, setOpen] = useState<number | null>(null)
  if (!runs.length) return <EmptyState title="No runs with work yet" description="Runs that found nothing to do are hidden." />
  return <ul className="agent-runs">{runs.map((run) => <li key={run.id}>
    <button type="button" className="agent-run-row" aria-expanded={open === run.id} onClick={() => setOpen(open === run.id ? null : run.id)}>
      <span className="agent-run-agent">{run.agent}</span>
      <span>{run.situations.map((s) => s.title).join('; ') || run.trigger_detail || run.trigger}</span>
      <span className="agent-run-meta">{run.situations.map((s) => pathLabel[s.path] ?? s.path).filter((v, i, a) => a.indexOf(v) === i).join(', ')} · {formatDateTime(run.started_at)}</span>
      <StatusBadge status={run.status} />
    </button>
    {open === run.id && <RunDetail id={run.id} />}
  </li>)}</ul>
}

function OutcomeCell({action, canApprove}: {action: AgentAction; canApprove: boolean}) {
  const client = useQueryClient()
  const change = useMutation({mutationFn: (value: Outcome) => relabelOutcome(action.id, value), onSuccess: () => client.invalidateQueries({queryKey: ['agents']})})
  const measured = ['EXECUTED', 'VERIFIED'].includes(action.status)
  return <span className="agent-outcome">
    <StatusBadge status={label(action.outcome || 'N/A')} tone={outcomeTone(action.outcome)} />
    {canApprove && measured && <select aria-label={`Outcome of action ${action.id}`} value="" disabled={change.isPending}
      onChange={(event) => event.target.value && change.mutate(event.target.value as Outcome)}>
      <option value="">Re-label…</option>
      {OUTCOMES.map((value) => <option key={value} value={value}>{label(value)}</option>)}
    </select>}
  </span>
}

export function AgentsPage() {
  const client = useQueryClient()
  const agents = useQuery(agentQueries.agents())
  const health = useQuery(agentQueries.health())
  const attention = useQuery(agentQueries.attention())
  const recent = useQuery(agentQueries.actions())
  const runs = useQuery(agentQueries.runs())
  const messages = useQuery(agentQueries.messages())
  const reports = useQuery(agentQueries.reports())
  const stopAll = useMutation({mutationFn: stopAllAgents, onSuccess: () => client.invalidateQueries({queryKey: ['agents']})})
  const canApprove = Boolean(health.data?.can_approve)
  const on = agents.data?.filter((a) => a.mode !== 'OFF').length ?? 0
  const people = attention.data?.needs_person ?? []
  const approvals = attention.data?.approvals ?? []

  return <div className="page agents-page">
    <PageHeader eyebrow="Operations" title="Agents"
      description="Agents do routine work through the engine's own controls, behind guard rules in code. Paper portfolios only, unless an agent is allowed on LIVE in the server settings." />
    {health.data && !health.data.enabled && <div className="agent-banner" role="status">Agents are switched off on the server (AGENTS_ENABLED=false). Nothing runs.</div>}
    {health.data?.enabled && !health.data.reasoning_available && <div className="agent-banner" role="status">No model is configured: agents use playbooks and rules only; judgment calls wait.</div>}
    {(health.data?.late_agents.length ?? 0) > 0 && <div className="agent-banner" role="alert">Late: {health.data?.late_agents.join(', ')} has not run for over five intervals.</div>}
    <section className="metric-grid">
      <TerminalMetric label="Agents on" value={`${on} of ${agents.data?.length ?? 7}`} helper="Mode is not Off" />
      <TerminalMetric label="Market" value={health.data ? PHASES[health.data.market_phase] ?? health.data.market_phase : '—'} helper="Sets how often each agent runs" />
      <TerminalMetric label="Needs a person" value={String(people.length)} helper="Only a person can fix these" trend={people.length ? 'negative' : 'neutral'} />
      <TerminalMetric label="Waiting approval" value={String(approvals.length)} helper="Proposed actions" trend={approvals.length ? 'negative' : 'neutral'} />
      <TerminalMetric label="Model spend today" value={health.data ? `$${health.data.llm_spent_today_usd.toFixed(2)}` : '—'} helper={health.data?.llm_budget_usd ? `of $${health.data.llm_budget_usd.toFixed(2)}` : 'shared intelligence budget'} />
    </section>
    {canApprove && <div className="agent-stop-all">
      <button type="button" className="button-secondary agent-danger" disabled={stopAll.isPending || on === 0}
        onClick={() => window.confirm('Switch every agent off and withdraw open proposals?') && stopAll.mutate()}><OctagonX aria-hidden="true" />Stop all agents</button>
      {stopAll.error && <ErrorState compact error={stopAll.error} />}
    </div>}

    <div className="agents-columns">
      <TerminalPanel id="agents-people" title="Needs a person" badge={people.length ? String(people.length) : undefined}>
        {attention.isLoading ? <Skeleton lines={3} /> : attention.error ? <ErrorState error={attention.error} /> : <NeedsPerson rows={people} />}
      </TerminalPanel>
      <TerminalPanel id="agents-approvals" title="Waiting for approval" badge={approvals.length ? String(approvals.length) : undefined}>
        {attention.isLoading ? <Skeleton lines={3} /> : attention.error ? <ErrorState error={attention.error} /> : <ApprovalList actions={approvals} canApprove={canApprove} />}
      </TerminalPanel>
    </div>

    <TerminalPanel id="agents-team" title="The agents">
      {agents.isLoading ? <Skeleton lines={6} /> : agents.error ? <ErrorState error={agents.error} onRetry={() => agents.refetch()} /> :
        <div className="agent-grid">{(agents.data ?? []).map((agent) => <AgentCard key={agent.name} agent={agent} canApprove={canApprove} />)}</div>}
      {!canApprove && health.data && <small className="agent-muted">You can watch the agents. Changing modes and approving actions needs an agent approver.</small>}
    </TerminalPanel>

    <div className="agents-columns">
      <TerminalPanel id="agents-runs" title="What the agents did">
        {runs.isLoading ? <Skeleton lines={5} /> : runs.error ? <ErrorState error={runs.error} /> : <RunList runs={runs.data ?? []} />}
      </TerminalPanel>
      <TerminalPanel id="agents-messages" title="Messages between agents">
        {messages.isLoading ? <Skeleton lines={5} /> : messages.error ? <ErrorState error={messages.error} /> :
          (messages.data ?? []).length ? <ul className="agent-messages">{(messages.data ?? []).map((m) => <li key={m.id}>
            <span className="agent-msg-route">{m.from} → {m.to === '*' ? 'all' : m.to}</span>
            <strong>{label(m.topic)}</strong> {m.text}
            <small className="agent-muted"> {formatDateTime(m.created_at)}</small></li>)}</ul>
          : <EmptyState title="No messages yet" description="Agents message each other when a finding belongs to another agent." />}
      </TerminalPanel>
    </div>

    <TerminalPanel id="agents-actions" title="Actions and outcomes" defaultOpen={false}>
      {recent.error ? <ErrorState error={recent.error} /> : <DataTable rows={recent.data ?? []} getRowKey={(r) => r.id} emptyTitle="No actions yet"
        columns={[
          {id: 'when', header: 'When', cell: (r) => formatDateTime(r.created_at)},
          {id: 'agent', header: 'Agent', cell: (r) => r.agent},
          {id: 'tool', header: 'Action', cell: (r) => label(r.tool)},
          {id: 'target', header: 'Target', cell: (r) => r.target},
          {id: 'risk', header: 'Risk', cell: (r) => <StatusBadge status={r.risk_level} tone={riskTone(r.risk_level)} />},
          {id: 'status', header: 'Status', cell: (r) => <><StatusBadge status={r.status} />{r.blocked_reason && <small className="agent-muted"> {r.blocked_reason}</small>}</>},
          {id: 'outcome', header: 'Outcome', cell: (r) => <OutcomeCell action={r} canApprove={canApprove} />},
          {id: 'by', header: 'Decided by', cell: (r) => r.decided_by || '—'},
        ]} />}
    </TerminalPanel>

    <TerminalPanel id="agents-reports" title="Daily reports" defaultOpen={false}>
      {reports.error ? <ErrorState error={reports.error} /> : (reports.data ?? []).length ?
        <ul className="agent-reports">{(reports.data ?? []).map((r) => <li key={r.date}><strong>{r.date}</strong><p className="agent-decision">{r.text}</p></li>)}</ul>
        : <EmptyState title="No reports yet" description="The Coordinator writes one at 16:30 on trading days." />}
    </TerminalPanel>
  </div>
}
