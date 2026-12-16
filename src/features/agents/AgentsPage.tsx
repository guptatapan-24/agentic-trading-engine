import {useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {Check, Play, X} from 'lucide-react'
import {DataTable, EmptyState, ErrorState, PageHeader, Skeleton, StatusBadge, TerminalMetric, TerminalPanel, formatDateTime} from '../../components/ui'
import type {StatusTone} from '../../components/ui/StatusBadge'
import {agentQueries, decideAction, runAgentNow, setAgentMode} from './queries'
import type {AgentAction, AgentMode, AgentRow, AgentRunRow} from './types'
import './agents.css'

const MODES: {value: AgentMode; label: string; help: string}[] = [
  {value: 'OFF', label: 'Off', help: 'Does nothing'},
  {value: 'OBSERVE', label: 'Observe', help: 'Records what it would do, never acts'},
  {value: 'PROPOSE', label: 'Propose', help: 'Every action waits for your approval'},
  {value: 'AUTO', label: 'Auto', help: 'Low and medium risk actions run at once; high risk ones go to Compliance'},
]

const AGENT_HELP: Record<string, string> = {
  execution: 'Keeps orders moving: cancels stuck strategy orders so the engine re-prices them, escalates rejects.',
  risk: 'Acts on live alerts and losses from the intelligence layer: acknowledges, pauses or flattens strategies.',
  strategy: 'Decides which strategies trade, from edge decay, performance, lessons and events; trades the agent portfolio.',
  rebalance: 'Runs the engine rebalancer when portfolios drift off target; reviews capital across strategies.',
  compliance: 'Reviews high risk actions by rule, brakes agents that keep failing, flags strategies with no risk policy.',
  coordinator: 'Reads every agent report, groups findings into incidents, decides the combined response.',
}

export const riskTone = (level: string): StatusTone => (level === 'CRITICAL' || level === 'HIGH' ? 'critical' : level === 'MEDIUM' ? 'warning' : 'neutral')
export const pathLabel: Record<string, string> = {PLAYBOOK: 'Fixed playbook', AI: 'AI reasoning', RULES: 'Rules', SKIPPED: 'Waiting for AI', RECORDED: 'Recorded'}

function AgentCard({agent}: {agent: AgentRow}) {
  const client = useQueryClient()
  const refresh = () => client.invalidateQueries({queryKey: ['agents']})
  const mode = useMutation({mutationFn: (value: AgentMode) => setAgentMode(agent.name, value), onSuccess: refresh})
  const run = useMutation({mutationFn: () => runAgentNow(agent.name), onSuccess: refresh})
  return <article className="agent-card" aria-label={agent.title}>
    <header>
      <h3>{agent.title}</h3>
      <StatusBadge status={agent.status} tone={agent.status === 'RUNNING' || agent.status === 'QUEUED' ? 'info' : agent.status === 'IDLE' ? 'positive' : undefined} />
    </header>
    <p className="agent-help">{AGENT_HELP[agent.name]}</p>
    <div className="agent-mode" role="radiogroup" aria-label={`${agent.title} mode`}>
      {MODES.map((item) => <button key={item.value} type="button" role="radio" aria-checked={agent.mode === item.value}
        className={agent.mode === item.value ? 'active' : ''} title={item.help} disabled={mode.isPending}
        onClick={() => agent.mode !== item.value && mode.mutate(item.value)}>{item.label}</button>)}
    </div>
    <dl className="agent-facts">
      <div><dt>Last run</dt><dd>{agent.last_run_at ? formatDateTime(agent.last_run_at) : 'not yet'}</dd></div>
      <div><dt>Every</dt><dd>{agent.interval_seconds < 120 ? `${agent.interval_seconds} s` : `${Math.round(agent.interval_seconds / 60)} min`} and on events</dd></div>
      <div><dt>Open situations</dt><dd>{agent.open_situations}</dd></div>
      <div><dt>Waiting approval</dt><dd>{agent.pending_actions}</dd></div>
    </dl>
    {agent.last_error && <p className="agent-error">Last error: {agent.last_error}</p>}
    {agent.restart_count > 0 && <small className="agent-muted">Restarted {agent.restart_count} times by the supervisor</small>}
    <button type="button" className="button-secondary" disabled={run.isPending || agent.mode === 'OFF'} onClick={() => run.mutate()}><Play aria-hidden="true" />Run now</button>
    {(mode.error || run.error) && <ErrorState compact error={mode.error || run.error} />}
  </article>
}

export function ApprovalList({actions}: {actions: AgentAction[]}) {
  const client = useQueryClient()
  const [notes, setNotes] = useState<Record<number, string>>({})
  const decide = useMutation({
    mutationFn: ({id, decision}: {id: number; decision: 'approve' | 'reject'}) => decideAction(id, decision, notes[id] ?? ''),
    onSuccess: () => client.invalidateQueries({queryKey: ['agents']}),
  })
  if (!actions.length) return <EmptyState title="Nothing waiting for you" description="Actions from agents in Propose mode, and high risk actions Compliance cannot approve, appear here." />
  return <ul className="agent-approvals">
    {actions.map((action) => <li key={action.id}>
      <div className="agent-approval-head">
        <StatusBadge status={action.risk_level} tone={riskTone(action.risk_level)} />
        <strong>{action.tool.replaceAll('_', ' ')}</strong> <span>{action.target}</span>
        <small className="agent-muted">from {action.agent}, {formatDateTime(action.created_at)}</small>
      </div>
      <p>{action.reason || 'No reason given.'}</p>
      <div className="agent-approval-actions">
        <input aria-label={`Note for action ${action.id}`} placeholder="Note (optional)" value={notes[action.id] ?? ''}
          onChange={(event) => setNotes({...notes, [action.id]: event.target.value})} />
        <button type="button" className="button-primary" disabled={decide.isPending} onClick={() => decide.mutate({id: action.id, decision: 'approve'})}><Check aria-hidden="true" />Approve</button>
        <button type="button" className="button-secondary" disabled={decide.isPending} onClick={() => decide.mutate({id: action.id, decision: 'reject'})}><X aria-hidden="true" />Reject</button>
      </div>
    </li>)}
    {decide.error && <ErrorState compact error={decide.error} />}
  </ul>
}

function RunDetail({id}: {id: number}) {
  const run = useQuery(agentQueries.run(id))
  if (run.isLoading) return <Skeleton lines={3} />
  if (run.error || !run.data) return <ErrorState compact error={run.error} />
  return <div className="agent-run-detail">
    {run.data.decision && <p className="agent-decision">{run.data.decision}</p>}
    {(run.data.steps ?? []).length > 0 && <ol className="agent-steps">{(run.data.steps ?? []).map((step, index) =>
      <li key={index}><code>{step.tool}</code> <small>{JSON.stringify(step.arguments)}</small></li>)}</ol>}
    {(run.data.actions ?? []).map((action) => <p key={action.id}><StatusBadge status={action.status} /> {action.tool.replaceAll('_', ' ')} on {action.target}{action.blocked_reason ? ` (${action.blocked_reason})` : ''}</p>)}
  </div>
}

function RunList({runs}: {runs: AgentRunRow[]}) {
  const [open, setOpen] = useState<number | null>(null)
  if (!runs.length) return <EmptyState title="No runs with work yet" description="Agents run every few seconds; runs that found nothing to do are hidden." />
  return <ul className="agent-runs">{runs.map((run) => <li key={run.id}>
    <button type="button" className="agent-run-row" aria-expanded={open === run.id} onClick={() => setOpen(open === run.id ? null : run.id)}>
      <span className="agent-run-agent">{run.agent}</span>
      <span>{run.situations.map((s) => s.title).join('; ') || run.trigger_detail || run.trigger}</span>
      <span className="agent-run-meta">{run.situations.map((s) => pathLabel[s.path] ?? s.path).filter((v, i, a) => a.indexOf(v) === i).join(', ')}
        {run.action_count ? ` · ${run.action_count} action${run.action_count === 1 ? '' : 's'}` : ''} · {formatDateTime(run.started_at)}</span>
      <StatusBadge status={run.status} />
    </button>
    {open === run.id && <RunDetail id={run.id} />}
  </li>)}</ul>
}

export function AgentsPage() {
  const agents = useQuery(agentQueries.agents())
  const health = useQuery(agentQueries.health())
  const pending = useQuery(agentQueries.actions('PROPOSED'))
  const recent = useQuery(agentQueries.actions())
  const runs = useQuery(agentQueries.runs())
  const messages = useQuery(agentQueries.messages())
  const situations = useQuery(agentQueries.situations())
  const enabled = agents.data?.filter((a) => a.mode !== 'OFF').length ?? 0

  return <div className="page agents-page">
    <PageHeader eyebrow="Operations" title="Agents"
      description="Six agents watch the intelligence layer and act on the platform through the engine's own controls. Paper portfolios only: every action refuses a live portfolio." />
    {health.data && !health.data.enabled && <div className="agent-banner" role="status">Agents are switched off on the server (AGENTS_ENABLED=false). Modes can be set, but nothing runs.</div>}
    {health.data && health.data.enabled && !health.data.reasoning_available && <div className="agent-banner" role="status">No AI model is configured: agents use fixed playbooks and rules only.</div>}
    <section className="metric-grid">
      <TerminalMetric label="Agents on" value={`${enabled} of ${agents.data?.length ?? 6}`} helper="Mode is not Off" />
      <TerminalMetric label="Waiting for you" value={String(health.data?.pending_actions ?? '—')} helper="Proposed actions" trend={(health.data?.pending_actions ?? 0) > 0 ? 'negative' : 'neutral'} />
      <TerminalMetric label="AI reasoning" value={health.data ? (health.data.reasoning_available ? 'Available' : 'Off') : '—'} helper="Uses the intelligence model and budget" />
      <TerminalMetric label="Agent portfolios" value={health.data?.trading_portfolios.length ? health.data.trading_portfolios.map((id) => `#${id}`).join(', ') : 'None'} helper="Where agents may place their own orders" />
    </section>

    <TerminalPanel id="agents-approvals" title="Waiting for your approval" badge={pending.data?.length ? String(pending.data.length) : undefined}>
      {pending.isLoading ? <Skeleton lines={3} /> : pending.error ? <ErrorState error={pending.error} /> : <ApprovalList actions={pending.data ?? []} />}
    </TerminalPanel>

    <TerminalPanel id="agents-team" title="The agents">
      {agents.isLoading ? <Skeleton lines={6} /> : agents.error ? <ErrorState error={agents.error} onRetry={() => agents.refetch()} /> :
        <div className="agent-grid">{(agents.data ?? []).map((agent) => <AgentCard key={agent.name} agent={agent} />)}</div>}
    </TerminalPanel>

    <div className="agents-columns">
      <TerminalPanel id="agents-runs" title="What the agents did">
        {runs.isLoading ? <Skeleton lines={5} /> : runs.error ? <ErrorState error={runs.error} /> : <RunList runs={runs.data ?? []} />}
      </TerminalPanel>
      <TerminalPanel id="agents-messages" title="Messages between agents">
        {messages.isLoading ? <Skeleton lines={5} /> : messages.error ? <ErrorState error={messages.error} /> :
          (messages.data ?? []).length ? <ul className="agent-messages">{(messages.data ?? []).map((m) => <li key={m.id}>
            <span className="agent-msg-route">{m.from} → {m.to === '*' ? 'all' : m.to}</span>
            <strong>{m.topic.replaceAll('_', ' ')}</strong> {m.text}
            <small className="agent-muted"> {formatDateTime(m.created_at)}</small></li>)}</ul>
          : <EmptyState title="No messages yet" description="Agents message each other when a finding belongs to another agent." />}
      </TerminalPanel>
    </div>

    <TerminalPanel id="agents-situations" title="Open situations">
      {situations.error ? <ErrorState error={situations.error} /> : <DataTable rows={situations.data ?? []} getRowKey={(r) => r.id}
        emptyTitle="No open situations" emptyDescription="Situations come from the intelligence layer's data and clear by themselves."
        columns={[
          {id: 'agent', header: 'Agent', cell: (r) => r.agent},
          {id: 'severity', header: 'Severity', cell: (r) => <StatusBadge status={r.severity} tone={riskTone(r.severity)} />},
          {id: 'title', header: 'Situation', cell: (r) => r.title},
          {id: 'status', header: 'Status', cell: (r) => <StatusBadge status={r.status} />},
          {id: 'seen', header: 'Last seen', cell: (r) => formatDateTime(r.last_seen)},
        ]} />}
    </TerminalPanel>

    <TerminalPanel id="agents-actions" title="All actions" defaultOpen={false}>
      {recent.error ? <ErrorState error={recent.error} /> : <DataTable rows={recent.data ?? []} getRowKey={(r) => r.id} emptyTitle="No actions yet"
        columns={[
          {id: 'when', header: 'When', cell: (r) => formatDateTime(r.created_at)},
          {id: 'agent', header: 'Agent', cell: (r) => r.agent},
          {id: 'tool', header: 'Action', cell: (r) => r.tool.replaceAll('_', ' ')},
          {id: 'target', header: 'Target', cell: (r) => r.target},
          {id: 'risk', header: 'Risk', cell: (r) => <StatusBadge status={r.risk_level} tone={riskTone(r.risk_level)} />},
          {id: 'status', header: 'Status', cell: (r) => <><StatusBadge status={r.status} />{r.blocked_reason && <small className="agent-muted"> {r.blocked_reason}</small>}</>},
          {id: 'by', header: 'Decided by', cell: (r) => r.decided_by || '—'},
        ]} />}
    </TerminalPanel>
  </div>
}
