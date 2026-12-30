export type BacktestStatus = 'QUEUED' | 'RUNNING' | 'DONE' | 'FAILED'

export interface BacktestDefaults {
  supported: boolean
  strategy_key: string
  timeframe: string
  version: number
  default_capital: string
  history_from: string | null
  history_to: string | null
  history_available: boolean
  history_error?: string
}

export interface BacktestHeadline {
  trades: number | null
  win_rate: number | null
  net_pnl: string | null
  return_pct: number | null
  max_drawdown: string | null
  charges: string | null
}

export interface BacktestSummary extends BacktestHeadline {
  wins: number
  gross_pnl: string
  average_net: string | null
  best_trade: string | null
  worst_trade: string | null
  profit_factor: number | null
  max_drawdown_pct: number | null
  charges_share_of_gross_pct: number | null
  exit_reasons: Record<string, number>
  decision_funnel: Record<string, number>
  sessions_replayed: number
  open_at_end: boolean
  // Capital the run needed, from the margin model (report only). Absent on older runs and when it could not be computed.
  capital?: BacktestCapital
}

export interface BacktestCapital {
  source: string
  required_deposit: string
  recommended_deposit: string
  binding_at: string | null
  binding_reason: string | null
  peak_blocked: string
  return_on_recommended_pct: number | null
  starting_capital: string
  lots: string
  lots_fit_starting_capital: number | null
  sessions_short: number
  planner_net_pnl: string
  sessions_without_previous_close: number
}

// Margin of one trade at entry and its peak while open; an empty object when it was not computed.
export interface BacktestTradeMargin {
  source?: string
  at?: string | null
  span?: number | string
  exposure?: number | string
  expiry_day_elm?: number | string
  blocked?: number | string
  premium_paid?: number | string
  premium_received?: number | string
  entry_cash_hedge_first?: number | string
  expiry_day_addon?: number | string
  peak_blocked_while_open?: number | string | null
  peak_at?: string | null
}

export interface BacktestRun {
  id: number
  kind: 'MANUAL' | 'NIGHTLY'
  status: BacktestStatus
  strategy_key: string
  timeframe: string
  version_number: number
  date_from: string
  date_to: string
  cost_multiplier: string
  starting_capital: string
  progress: number
  sessions_total: number
  sessions_done: number
  error: string
  created_at: string
  finished_at: string | null
  headline: BacktestHeadline
  summary?: Partial<BacktestSummary>
  assumptions?: Record<string, unknown>
  parameters?: Record<string, unknown>
  warnings?: {code: string; count: number; detail?: string}[]
}

export interface BacktestLeg {
  role: string
  side: 'BUY' | 'SELL'
  right: 'C' | 'P'
  strike: string
  expiration: string
  quantity: string
  entry_price?: string
  exit_price?: string
}

export interface BacktestTrade {
  sequence: number
  structure: string
  expiry: string
  opened_at: string
  closed_at: string | null
  exit_reason: string
  lots: number
  entry: {entry_score?: string; exit_detail?: string; decided_at?: string; why?: EntryWhy}
  exit?: ExitWhy
  legs: BacktestLeg[]
  entry_credit: string
  gross_pnl: string
  charges: string
  net_pnl: string
  margin?: BacktestTradeMargin
}

export interface BacktestEquityPoint {
  session_date: string
  equity: string
  realised_net: string
  open_pnl: string
  charges: string
  // The session's highest blocked margin and deposit needed; null when the margin was not computed.
  margin_blocked?: string | null
  deposit_needed?: string | null
}

export interface NightlyCheck {
  id: number
  session_date: string
  status: 'PASS' | 'MISMATCH' | 'NO_LIVE_DATA' | 'SKIPPED' | 'FAILED'
  mismatches: Record<string, unknown>[]
  counts: {live_bars?: number; compared?: number; matched?: number; not_compared?: number; fills_checked?: number}
  detail: string
  updated_at: string
}

export interface EntryWhy {
  rps_score?: string | null
  rps_components?: Record<string, number | null> | null
  spot?: string | number | null
  atr_support?: number | null
  atr_resistance?: number | null
  pop_percent?: number
  tqs?: number
  tqs_factor_coverage?: number
  decision_band?: string
  net_expected_pnl?: number
  max_profit?: number
  max_loss?: number
  entry_cashflow?: number
  round_trip_cost?: number
  breakeven_lower?: number
  breakeven_upper?: number
  upper_breach?: number
  lower_breach?: number
}

export interface ExitWhy {
  code?: string
  detail?: string
  decided_at?: string | null
  spot?: string | number | null
  stop_cost_to_close?: number | null
  days_to_expiry?: number
  days_held?: number
  metrics?: Record<string, unknown>
}

export interface LiveStructure {
  decided_at: string
  structure: string
  version: number | null
  entry_score: string
  expiry: string | null
  legs: string[]
  status: 'CLOSED' | 'OPEN' | 'NOT_FILLED'
  net_pnl: string | null
  charges: string
}

export interface LiveComparison {
  live_entries: number
  live_closed: number
  live_net_pnl: string
  live_charges: string
  live_versions: number[]
  backtest_entries: number
  backtest_net_pnl: string
  backtest_version: number
  matched_entries: number
  same_strikes: number
  pairs: {
    live: LiveStructure | null
    backtest: {sequence: number; structure: string; decided_at?: string; legs: string[]; net_pnl: string; exit_reason: string} | null
    same_structure: boolean
    same_strikes: boolean
  }[]
}
