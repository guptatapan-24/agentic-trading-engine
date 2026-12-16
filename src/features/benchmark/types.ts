// Weekly CAGR (Backend/docs/scorecard/WEEKLY_CAGR_ALPHA.md). Fractions are plain numbers (0.012 = 1.2%).
export type Num = number | null

export interface Week {
  week: string; start: string; end: string; reference: string; days: number; trading_days: number
  state: 'Complete' | 'Week to date'
  // 'Week' = previous week's last close -> this week's last close; 'Last 7 days' = rolling 7 days ending on `end`
  window?: string; before_first_day?: boolean; nifty_start_date?: string | null
  pnl: Num; nav_start: Num; nav_end: Num; return: Num; cagr: Num
  nifty_start: Num; nifty_end: Num; nifty_return: Num; nifty_cagr: Num
  excess_return: Num; cagr_difference: Num; risk_free_return: Num; alpha: Num
  /** Data status of the since-inception beta behind `alpha` ("OK", "Low data…", "Insufficient data"). */
  alpha_status?: string
}

export interface SinceInception {
  start: string; end: string; days: number; pnl?: Num; return: Num; cagr: Num; nifty_start: Num; nifty_end: Num
  nifty_return: Num; nifty_cagr: Num; excess_return: Num; cagr_difference: Num; status: string
  indicative_only?: boolean   // fewer than min_days_any days annualised: show greyed, never as the headline
}

export interface Alpha {
  n: number; alpha_daily: Num; alpha_annual: Num; beta: Num; r_squared: Num; alpha_t: Num; correlation: Num; status: string
}

export interface CapitalTable {
  rows: {capital: number; strategy_cagr: Num; nifty_cagr: Num; difference: Num; configured: boolean}[]
  break_even_capital: Num; text: string
}

export interface Leg {
  instrument_id: number; symbol: string; expiry: string | null; strike: Num; type: string; quantity: number
  average: Num; mark: Num; mark_fresh: boolean | null; status: 'Open' | 'Closed'; unrealised: Num; realised_net: number
}

export interface Legs {
  rows: Leg[]; first_fill: string | null; realised_net: number; unrealised: Num; running_pnl: Num
  marks_at: string | null; mark_quality: string | null; marks_per_leg: boolean
}

export interface Report {
  instance_key: string; name: string; kind: string; mode: string; currency: string; capital: Num; as_of: string
  data_tier: number | null; status: string; notes: string[]
  week: Week | null; since_inception: SinceInception | null
  alpha_since_inception: Alpha | null; alpha_recent: Alpha | null
  weeks?: Week[]
  /** Current ISO week from the previous week's last close, not annualised; null when the week is complete. */
  monday_to_date?: Week | null
  data_quality?: {carried_forward_days: number; nifty_missing_days: Num}
  series?: {date: string; nav: number; strategy_index: number; nifty_close: Num; nifty_index: Num}[]
  what_if_capital?: {since_inception: CapitalTable; week: CapitalTable | null}
  legs?: Legs | null
}

export interface BenchmarkSync {
  id: number; trigger: string; status: 'RUNNING' | 'OK' | 'FAILED' | string; started_at: string; finished_at: string | null
  stored: number; source: string; first_date: string | null; last_date: string | null
  /** FAILED: the reason. OK: an optional note, e.g. today's close not available yet. */
  error: string
}

export interface BenchmarkStatus {
  symbol: string; label: string; closes: number; last_date: string | null; last_close: Num; source: string | null
  fetched_at: string | null
  /** Latest NIFTY fetch attempt (button, beat or scoring run); null before the first one. */
  last_sync?: BenchmarkSync | null
}

export interface BenchmarkRow {
  instance_key: string; name: string; kind: string; mode: string; currency: string; source: string; status_text: string
  report: Report | null
}

export interface BenchmarkSummary {
  as_of: string | null; mode: string; benchmark: BenchmarkStatus; rows: BenchmarkRow[]
  risk_free: Record<string, number>; thresholds: {min_days_cagr: number; min_days_any: number; min_returns: number}
}

export interface BenchmarkDetail {as_of: string | null; mode: string; benchmark: BenchmarkStatus; report: Report | null}
