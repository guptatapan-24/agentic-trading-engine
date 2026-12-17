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
  // NIFTY 50 TRI (dividends reinvested) over the same dates; the headline and alpha stay on the price index
  nifty_tri_start?: Num; nifty_tri_end?: Num; nifty_tri_return?: Num; nifty_tri_cagr?: Num; cagr_difference_tri?: Num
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
  // Benchmarks beyond NIFTY (Backend/docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8); absent on an older backend
  structure?: string | null; underlying?: string | null
  risk?: Risk; vs_index?: VsIndex; vs_peers?: VsPeers; benchmarks_error?: string
}

export interface RiskMeasure {value: Num; status: string | null; rating: string | null}
export interface Capture {weeks: number; up_weeks: number; down_weeks: number; up_capture: Num; down_capture: Num; win_weeks: Num; status: string}
export interface Risk {
  cagr?: RiskMeasure; absolute_return?: RiskMeasure
  calmar: RiskMeasure; max_drawdown: RiskMeasure; longest_underwater: RiskMeasure; sharpe: RiskMeasure; sortino: RiskMeasure
  volatility: RiskMeasure; cvar_95_weekly: RiskMeasure; capture: Capture
}

export interface VsIndex {
  index_key: string | null; index_label: string | null; note: string | null
  index_start: string | null; index_end: string | null; index_return: Num; index_cagr: Num; index_max_drawdown: Num
  excess_cagr: Num; alpha_annual: Num; beta: Num; r_squared: Num; n: number; alpha_status: string
  cagr_status: string; indicative_only: boolean
}

export interface VsPeers {
  thetarules: null | {peer_id: string; name: string; cagr: Num; max_dd: Num; calmar: Num; stale: boolean; cagr_gap: Num
    calmar_gap: Num; ytd: Num; ytd_gap: Num; ours_ytd: Num; ours_ytd_partial: boolean | null}
  quantsapp: null | {count: number; basis: string; median_per_lot_year: number; best_per_lot_year: number; best_name: string
    ours_per_lot_year: Num; ours_lots_per_position: Num; gap: Num; stale: boolean}
  crisil_cat3: null | {peer_id: string; cagr: number; gap: Num; stale: boolean}
  live_peers: null | {count: number; median_cagr: number; percentile: number}
  published_backtests: null | {count: number; percentile: number}
  ours?: {ytd: Num; ytd_partial: boolean; pnl_per_year: Num; lots: Num}
  cagr_status?: string; indicative_only?: boolean
}

export interface IndexMetrics {
  start: string | null; end: string | null; days: number; cagr: Num; max_drawdown: Num; calmar: Num; sharpe: Num
  status: string; indicative_only: boolean
}
export interface PassiveIndex extends IndexMetrics {
  key: string; label: string; rule: Record<string, number> | null; capital: Num; positions: number
}
export interface MarketIndex extends IndexMetrics {key: string; label: string; kind: string; note: string; closes: number}
export interface Benchmarks {
  indices: PassiveIndex[]; market?: MarketIndex[]
  chain: {first: string | null; last: string | null; days_ok: number; days_missing: number; days_not_yet: number
    last_fetched: string | null; source: string}
  settings: Record<string, unknown>; costs: string
}

export interface Peer {
  peer_id: string; enabled: boolean; provider: string; name: string; kind: string; structure: string; underlying: string
  data_kind: string; verification: string; source: string; source_url: string; as_of: string | null; checked_on: string | null
  review_days: number; period_start: string | null; period_end: string | null
  cagr: Num; max_dd: Num; sharpe: Num; calmar: Num; alpha_annual: Num; beta: Num
  pnl_inr: Num; pnl_inr_after_costs: Num; max_dd_inr: Num; trades: number | null; win_rate: Num; profit_factor: Num; lots: Num
  ytd_return: Num; ytd_year: number | null; worst_year: Num; holding: string | null; expiry_cycle: string | null
  capital_basis: string; net_of_costs: string; notes: string; updated_by: string; updated_at: string
  fetch?: string; fetch_url?: string; yearly_returns?: Record<string, number | null> | null; last_changed?: string | null
  scrape_status?: string; stale: boolean
  metrics_source?: string; calmar_calc?: Num; pnl_inr_per_lot_year?: Num; pnl_basis?: string | null
  series_start?: string; series_end?: string; series_points?: number; series_periods?: number; series_status?: string
}

export interface PeerRefresh {
  id: number; trigger: string; day: string | null; status: string; started_at: string; finished_at: string | null
  failed: string[]; partial: string[]; added: string[]; tri: {stored?: number; error?: string; note?: string} | null; error: string
}

export interface IndexTrade {
  opened: string; expiry: string; legs: string | unknown; lot_size: number; spot_open: Num; spot_expiry: Num
  settle_source: string; credit: Num; charges: Num; net_pnl: Num; status: string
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
  benchmarks?: Benchmarks; peers?: Peer[]; peer_refresh?: PeerRefresh | null
  context?: {sebi_fy26_individual_fo_loss_share: number; note: string; source_url: string}
}

export interface BenchmarkDetail {as_of: string | null; mode: string; benchmark: BenchmarkStatus; report: Report | null}
