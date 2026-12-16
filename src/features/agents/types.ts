export type AgentMode = 'OFF' | 'OBSERVE' | 'PROPOSE' | 'AUTO'

export interface AgentRow {
  name: string
  title: string
  mode: AgentMode
  status: string
  wake_requested: boolean
  wake_reason: string
  last_run_at: string | null
  last_finished_at: string | null
  last_error: string
  run_count: number
  restart_count: number
  interval_seconds: number
  open_situations: number
  pending_actions: number
  unread_messages: number
}

export interface AgentAction {
  id: number
  agent: string
  tool: string
  risk_level: 'LOW' | 'MEDIUM' | 'HIGH' | 'CRITICAL'
  status: string
  target: string
  reason: string
  blocked_reason: string
  portfolio_id: number | null
  strategy_instance_id: number | null
  decided_by: string
  decided_at: string | null
  decision_note: string
  created_at: string
  executed_at: string | null
  expires_at: string | null
  run_id: number | null
  arguments?: Record<string, unknown>
  result?: Record<string, unknown>
  verification?: Record<string, unknown>
}

export interface RunSituation {
  key: string
  kind: string
  severity: string
  title: string
  path: 'PLAYBOOK' | 'AI' | 'RULES' | 'SKIPPED' | 'RECORDED'
  summary?: string
  note?: string
}

export interface AgentRunRow {
  id: number
  agent: string
  trigger: string
  trigger_detail: string
  status: string
  situations: RunSituation[]
  decision: string
  llm_calls: number
  cost_usd: number
  error: string
  started_at: string
  finished_at: string | null
  action_count: number
  steps?: {situation: string; tool: string; arguments: Record<string, unknown>; result: unknown}[]
  actions?: AgentAction[]
}

export interface AgentMessageRow {
  id: number
  from: string
  to: string
  topic: string
  text: string
  priority: string
  status: string
  created_at: string
}

export interface AgentSituationRow {
  id: number
  agent: string
  kind: string
  severity: string
  title: string
  status: string
  strategy_instance_id: number | null
  portfolio_id: number | null
  first_seen: string
  last_seen: string
}

export interface AgentsHealth {
  enabled: boolean
  paper_only: boolean
  reasoning_available: boolean
  late_agents: string[]
  trading_portfolios: number[]
  pending_actions: number
}
