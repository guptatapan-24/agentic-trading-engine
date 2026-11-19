// Shapes returned by /api/v1/scorecard/*. Every number comes from stored engine results; nothing is computed here.

export interface Measure {
  label: string; value: number | string | null; unit: 'fraction' | 'ratio' | 'money' | 'trading days'
  status: string; rating: 'Healthy' | 'Look closer' | 'Red flag' | 'n/a' | null; rule: string | null
}

export interface DataQuality {
  bars_expected?: number; bars_evaluated?: number; bar_coverage?: number | null; not_evaluated_bars?: number; duplicate_rows?: number
  carried_forward_days?: number; stale_marks?: number; close_snapshots?: number; close_snapshot_missing?: boolean
  unattributed_fills?: number; time_in_market?: number | null; trade_source_mismatch?: string | null
  reconciliation?: {engine_realised_net: number; recorded_realised_net: number | null; ok: boolean; basis: string}
}

export interface Result {
  instance_key: string; name: string; kind: string; mode: string; currency: string; data_tier: number | null
  trade_source: string; capital: number | null
  period: {first_day?: string; last_day?: string; calendar_days?: number; daily_returns?: number; weekly_returns?: number}
  trades: {closed?: number; open?: number}; drawdown_dates: {peak?: string; trough?: string; recovered?: string | null}
  measures: Record<string, Measure>; data_quality: DataQuality; notes: string[]; error: string | null; run_id: string; run_finished_at: string | null
}

export interface SummaryRow { instance_key: string; name: string; kind: string; source: string; mode: string; currency: string; started_at: string | null; status: string; result: Result | null }

export interface Settings {
  risk_free: Record<string, number>; min_days_cagr: number; min_days_any: number; min_returns: number; min_weeks_tail: number; min_trades: number
  stale_mark_seconds: number; close_retry_minutes: number; eod_delay_minutes: number; reconcile_tolerance: number
}

export interface Summary {
  as_of: string | null; mode: string; settings: Settings; rows: SummaryRow[]; banners: {level: 'RED' | 'AMBER'; text: string}[]
  last_run: {run_id: string; as_of: string; status: string; started_at: string; finished_at: string | null; trigger: string; error: string} | null
}

export interface EquityRow { date: string; pnl: number; capital: number | null; equity: number | null; nav: number | null; daily_return: number | null; carried_forward: boolean; mark_source: string }
export interface TradeRow {
  position_id: string; entry_time: string | null; exit_time: string | null; structure: string; legs: unknown[]; status: string
  pnl_gross: number | null; fees: number | null; pnl_net: number | null; days_held: number | null; credit: number | null
  exit_reason: string; unrealised_at_last_mark: number | null; source: string; note: string
}
export interface InstanceDetail {
  as_of: string | null; mode: string; result: Result | null; equity: EquityRow[]; trades: TradeRow[]
  history: {as_of: string; run_id: string; values: Record<string, number | string | null>}[]
  capital_history: {effective_from: string; capital: number; source: string}[]
}
export interface TodayRow { instance_key: string; mode: string; ts: string; running_pnl: number; realised_net: number; unrealised: number; open_positions: number; mark_quality: string; currency: string }
export interface CalendarDay { date: string; is_trading_day: boolean; session_open: string | null; session_close: string | null; kind: string; name: string; source: string; conflict: string }

export const MEASURE_KEYS = ['cagr', 'absolute_return', 'calmar', 'max_drawdown', 'longest_underwater', 'sharpe', 'sortino', 'volatility',
  'cvar_95_weekly', 'profit_factor', 'win_rate', 'expectancy', 'cost_drag'] as const
