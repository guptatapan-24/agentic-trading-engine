export type AgentMode = 'OFF' | 'OBSERVE' | 'PROPOSE' | 'AUTO'
export type MarketPhase = 'PRE_OPEN' | 'SESSION' | 'POST_CLOSE' | 'NIGHT'
export type Outcome = 'PENDING' | 'HELPED' | 'NO_EFFECT' | 'HURT' | 'TOO_EARLY' | 'N/A'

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
  interval_seconds: number | null
  open_situations: number
  pending_actions: number
  unread_messages: number
}

export interface AgentAction {
  id: number
  agent: string
  tool: string
  risk_level: string
  status: string
  target: string
  target_key: string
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
  outcome: Outcome | string
  outcome_detail: Record<string, unknown>
  outcome_checked_at: string | null
  arguments?: Record<string, unknown>
  result?: Record<string, unknown>
}

export interface AgentSituationRow {
  id: number
  agent: string
  key: string
  kind: string
  severity: string
  title: string
  status: string
  needs_person: boolean
  facts: Record<string, unknown>
  portfolio_id: number | null
  strategy_instance_id: number | null
  first_seen: string
  last_seen: string
}

export interface RunSituation {
  key: string
  title: string
  path: string
  severity?: string
}

export interface AgentRunRow {
  id: number
  agent: string
  trigger: string
  trigger_detail: string
  market_phase: MarketPhase | string
  status: string
  situations: RunSituation[]
  decision: string
  llm_calls: number
  cost_usd: number
  error: string
  started_at: string
  finished_at: string | null
  steps?: {tool: string; arguments: Record<string, unknown>; result?: unknown}[]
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
  correlation_id: string
}

export interface AgentsAttention {
  needs_person: AgentSituationRow[]
  approvals: AgentAction[]
}

export interface AgentsHealth {
  enabled: boolean
  market_phase: MarketPhase
  reasoning_available: boolean
  can_approve: boolean
  agents: Record<string, {mode: AgentMode; status: string}>
  late_agents: string[]
  live_agents: string[]
  llm_spent_today_usd: number
  llm_budget_usd: number
  pending_actions: number
}

export interface AgentDailyReport {
  date: string
  text: string
  content: Record<string, unknown>
  updated_at: string
}
