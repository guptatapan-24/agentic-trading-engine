// Strategy Selection board payload (backend: apps/strategy_selection/pipeline.py). Shadow only.

export type RuleMode = 'ENFORCED' | 'SHADOW' | 'RETIRED' | 'INFO'
export type CheckStatus = 'PASS' | 'FAIL' | 'UNAVAILABLE' | 'NOT_CONFIGURED' | 'INFO'
export type Decision = 'SELECTED' | 'ELIGIBLE' | 'AWAITING' | 'REJECTED'

export interface Check {
  rule_id: string
  label: string
  group: string
  observed: unknown
  threshold: unknown
  comparator: string
  status: CheckStatus
  mode: RuleMode
  source: string
  value_status: string
  detail: string
  param: string | null
  blocks: boolean
  awaits: boolean
  shadow_fail: boolean
}

export interface Breach {measure: string; call_side: number | null; put_side: number | null; either_side: number; method: string; std_error: number}

export interface CandidateLeg {
  side: 'SELL' | 'BUY'
  role: string
  right: 'C' | 'P'
  strike: number
  expiry: string
  bid: number | null
  ask: number | null
  iv: number | null
  delta: number | null
  oi: number | null
  volume: number | null
  quote_age_s: number | null
  conid: string | null
}

export interface EngineView {
  available: boolean
  reason?: string
  tqs?: number
  tqs_threshold?: number
  tqs_coverage?: number
  tqs_unmeasured_factors?: string[]
  decision_band?: string
  size_multiplier?: number
  selection_score?: number | null
  risk_adjusted_return?: number | null
  net_expected_pnl?: number
  engine_would_accept?: boolean | null
  engine_rejection?: string | null
  verdict_applies?: boolean
  verdict_note?: string
  gate_failures?: string[]
  graded_shortfalls?: string[]
  gates?: Record<string, boolean>
  routed?: boolean
  routed_order?: string[]
  round_trip_cost?: number
  cost_basis?: string
  breach_method?: string
  entry_signal?: Record<string, unknown>
  profile?: Record<string, unknown>
  min_net_pnl?: number
}

export interface Candidate {
  candidate_id: string
  instance_id: number
  instance_name: string
  structure: string
  template_key: string
  expiry: string
  trading_dte: number | null
  width: number
  method: string
  legs: CandidateLeg[]
  notes: string[]
  metrics: Record<string, any>
  metric_flags: Record<string, string>
  decision: Decision
  display_state: string
  rank: number | null
  engine_rank: number | null
  reason: string
  engine: EngineView
  engine_tqs_factors?: Record<string, number | null> | null
}

export interface DecisionRecord {
  candidate_id: string
  decision: Decision
  display_state: string
  rank: number | null
  reason: string
  decision_mode: string
  data_provenance: string
  failed: Check[]
  awaiting: Check[]
  shadow_flags: Check[]
  passed: Check[]
  not_configured: Check[]
  retired: Check[]
  info: Check[]
}

export interface StructureRecord {
  key: string
  structure: string
  instance_id: number
  instance_name: string
  profile: string
  instance_state: string
  status: string
  display_state: string
  checks: Check[]
  blocking: string[]
  awaiting: string[]
  shadow_flags: string[]
  counts: Record<string, number>
}

export interface InstanceRecord {
  instance_id: number
  name: string
  definition_key: string
  structures: string[]
  profile: string
  profile_thresholds: Record<string, number | null>
  engine_state: string
  state: string
  execution_mode: string
  enabled: boolean
  lots: number
  pending_order_ref: string | null
  monitoring_age_s: number | null
  last_loss_exit_at: string | null
  open_positions: {structure: string; expiry: string | null; short_strikes: unknown[]}[]
  engine_gate: Record<string, unknown>
  engine_path?: 'TWO_SIDED_SELECTOR' | 'RANKED_TEMPLATES'
  engine_decision?: {status?: string; reason?: string; evaluated_at?: string; entry_score?: string | number; entry_threshold?: string | number; selection_evidence?: Record<string, unknown>}
}

export interface ChainCaptureInfo {expiry: string; captured_at: string; observed_at: string; age_s: number; strikes: number; source_instance_id: number | null}
export interface ChainSourceInfo {source: 'STRATEGIES' | 'IBKR'; max_age_s?: number; captures: ChainCaptureInfo[]}

export interface ConfigParameter {
  path: string
  value: unknown
  status: string
  phase: number | null
  retire_stage: number | null
  mode: RuleMode
  source: string
  test_values: unknown[] | null
  overridden: boolean
}

export interface BoardPayload {
  market: Record<string, any>
  freshness: Check[]
  regime: {
    regime: string
    reason: string[]
    nodes: Record<string, Check[]>
    supporting: Record<string, any>
    permitted_structures: string[]
    whitelist_mode: RuleMode
    decision_time: Check & {slot: string | null; next: string}
  }
  instances: InstanceRecord[]
  structures: StructureRecord[]
  candidates: Candidate[]
  decisions: Record<string, DecisionRecord>
  ranking: Record<string, string[]>
  top_candidates: {instance_id: number; instance_name: string; candidate_id: string | null; reason: string}[]
  config: {version: string; rollout_stage: number; run_mode: string; overrides: Record<string, unknown>; parameters: ConfigParameter[]}
  exit_plan: {note: string; items: {param: string; label: string; value: unknown; status: string; source: string}[]}
  legend: Record<string, string>
  run: {run_id: number; run_key: string; trigger: string; decision_slot: string; evaluated_at: string; reevaluated?: boolean}
}

export interface RunSummary {
  run_id: number
  run_key: string
  portfolio_id: number
  trigger: string
  status: string
  decision_slot: string
  rollout_stage: number
  run_mode: string
  underlying: string
  provenance: string
  regime: string
  candidate_count: number
  selected_count: number
  error: string
  created_at: string
  completed_at: string | null
  as_of: string | null
  rules_version: string
}

export interface RunWithPayload extends RunSummary {payload: BoardPayload}

export interface LatestResponse {run: RunWithPayload | null; pending: RunSummary | null}

export interface SelectionMeta {
  enabled: boolean
  rules_version: string
  rollout_stages: number[]
  rollout_stage_default: number
  run_modes: string[]
  handoff: string
  decision_times: string[]
  market_zone: string
  gating_presets: Record<'engine' | 'analyst', Record<string, string>>
  parameters: ConfigParameter[]
}

export interface ShadowRow {
  run_id: number
  run_created_at: string
  trigger: string
  decision_slot: string
  regime: string
  candidate_id: string
  instance_id: number
  instance_name: string
  structure: string
  method: string
  expiry: string | null
  trading_dte: number | null
  decision: string
  rank: number | null
  engine_would_accept: boolean | null
  shadow_flags: string[]
  reason: string
  predicted_pop: number | null
  predicted_net_ev: number | null
  credit_exec: number | null
  units: number | null
  executed: false
  outcome_status: string
  settlement_price: number | null
  settlement_basis: string
  outcome_net_pnl: number | null
}

export interface ShadowResponse {
  rows: ShadowRow[]
  total: number
  limit: number
  offset: number
  summary: Record<string, {n: number; avg_net_pnl: number; pct_profitable: number}>
  note: string
}
