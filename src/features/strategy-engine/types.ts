// Shapes returned by /api/v1/strategy-engine/*. Every number shown on the screen comes from these responses.

export interface Check {
  rule_id: string; label: string; group: string; observed: unknown; threshold: unknown; comparator: string
  status: 'PASS' | 'FAIL' | 'UNAVAILABLE' | 'NOT_CONFIGURED' | 'INFO'; mode: 'ENFORCED' | 'SHADOW' | 'RETIRED' | 'INFO'
  source: string; value_status: string; detail: string; blocks: boolean; awaits: boolean; shadow_fail: boolean
}

export interface Leg {
  con_id: number | null; sec_type: string; expiry: string | null; strike: number | null; right: string | null; side: string
  bid: number | null; ask: number | null; delta?: number | null; iv?: number | null; quote_ts?: string | null; quote_age_s?: number | null
  symbol?: string
}

export interface Opportunity {
  candidate_id: string; strategy: string; instrument: string; description: string; legs: Leg[]; quantity: number; lots: number
  entry_net: number | null; max_loss: number | null; max_profit: number | null; capital_required: number | null
  net_ev: number | null; pop: number | null; breach: number | null; defined_risk: boolean; checks: Check[]
  exit_plan: Record<string, unknown>; metrics: Record<string, unknown>; flags: Record<string, string>; direction: string | null
  stage: string; blockers: string[]; risk_checks: Check[]; regime_fit: string; regime_fit_score: number; mode: string
  rank: number | null; rank_reason: string; rank_key: number | null; validation: string; source_strategy?: string | null
  exec_rank?: number; reason?: string
}

export interface StrategyResult {
  id: string; name: string; family: string; mode: string; regime_fit: {fit: string; score: number; reason: string}
  missing_inputs: string[]; signal: boolean; signal_checks: Check[]; opportunities: Opportunity[]; explanation: string
  peer_only?: boolean
}

export interface Dimension { value: unknown; reading: string; available: boolean; note: string }

export interface InputState { name: string; available: boolean; as_of: string | null; source: string; note: string }

export interface RegimeAssessment {
  as_of: string; observed: string; confirmed: string; confidence: number; vol_state: string | null; transition: boolean
  pending_regime: string | null; pending_count: number; confirmation_needed: number; counted: boolean; trigger: string
  dimensions: Record<string, Dimension>; evidence: string[]; conflicts: string[]; data_freshness: Record<string, InputState>
  legacy_regime: string; data_uncertain: boolean
}

export interface Run {
  run_id: string; trigger: string; as_of: string; engine_version: string; connected: boolean; spot: number | null
  inputs: Record<string, InputState>; account: Record<string, number | string> | null; regime: RegimeAssessment
  config: {version: string; rollout_stage: number}; execution: {mode: string; entry_gates: string[]}
  strategies: Record<string, StrategyResult>; execution_queue: string[]; budget_nlv: number | null; lot_size: number | null
  order_lot: number | null
}

export interface Alert { key: string; level: 'RED' | 'AMBER'; message: string; position_id: string | null; first_at: string; last_at: string; count: number; active?: boolean }

export interface EngineStatus {
  engine_version: string; now: string
  ibkr: {connected: boolean; account?: string; paper_account?: boolean | null; paper_session?: boolean; mode?: string; session_name?: string
    market_data_type?: number; last_error?: string | null; status?: string}
  execution_mode: string; execution_mode_problems: string[]; requested_mode: string; requested_mode_source: string
  kill_switch: boolean; pause_exits: boolean; entry_gates: string[]
  scheduler: {running: boolean; last_cycle: string | null; last_monitor: string | null; last_error: string | null}
  paper_lifecycle_verified: {at: string; account: string} | null; last_run: {run_id: string; as_of: string; trigger: string} | null
  strategies_registered: number; rollout_stage: number; alerts: Alert[]; data_policy: string
}

export interface Parameter { name: string; value: unknown; unit?: string; status: string; source: string }

export interface StrategyDescription {
  id: string; name: string; family: string; family_label: string; instrument: string; defined_risk: boolean
  suitable: string[]; conditional: string[]; unsuitable: string[]; supports: string; invalidates: string; risk: string; data: string[]
  parameters: Parameter[]; logic: string; mode: string
  last: {regime_fit?: {fit: string; reason: string}; signal?: boolean; explanation?: string; missing_inputs?: string[]; peer_only?: boolean}
  n_opportunities: number; best_stage: string | null; signal_checks: Check[]
  positions: {position_id: string; status: string; opened_at: string; closed_at: string | null; realised_pnl: number | null; mode: string}[]
}

export interface RegimeResponse {
  current: RegimeAssessment | null; history: {ts: string; observed: string; confirmed: string; confidence: number; vol_state: string; counted: boolean; trigger: string}[]
  transitions: {ts: string; from: string; to: string}[]; regimes: string[]; families: Record<string, string>; hysteresis_rule: string
  matrix: Record<string, {name: string; family: string; suitable: string[]; conditional: string[]; unsuitable: string[]}>
}

export interface Order {
  order_ref: string; ts: string; strategy: string; candidate_id: string | null; purpose: string; mode: string; status: string
  order_type: string; limit_price: number | null; quantity: number | null; filled: number; avg_fill_price: number | null; detail: string | null
}
export interface Fill { exec_id: string; order_ref: string | null; ts: string; symbol: string; side: string; quantity: number | null; price: number | null; commission: number | null }
export interface DecisionRow { ts: string; run_id: string | null; strategy: string | null; candidate_id: string | null; stage: string; outcome: string; reason: string; actor: string }

export interface EnginePosition {
  position_id: string; parent_id: string | null; strategy: string; mode: string; opened_at: string; status: string
  entry_order_ref: string | null; exit_order_ref: string | null; exit_rule: string | null; legs: string; entry_net: number | null
  quantity: number | null; multiplier: number | null; max_loss: number | null; closed_at: string | null; realised_pnl: number | null
  unrealised_pnl: number | null; mark_ts: string | null; detail: string | null
}

export interface PortfolioResponse {
  account: Record<string, number | string> | null; account_as_of: string | null
  broker_positions: {account: string; con_id: number; sec_type: string; symbol: string; right: string; strike: number; expiry: string; position: number; avg_cost: number; market_price: number}[] | {error: string}
  engine_positions: EnginePosition[]; performance: {strategy: string; mode: string; trades: number; wins: number; net_pnl: number}[]; note: string
}

export interface ConfigResponse {
  version: string; rollout_stage: number
  parameters: {path: string; value: unknown; status: string; source: string; mode: string; phase: number | null; retire_at_stage: number | null}[]
  profiles: Record<string, unknown>; strategy_profiles: Record<string, string>
}

export interface GatewaySessionRow { id: string; name: string; mode: string; status: string; commands_enabled: boolean; market_data_type: string }
