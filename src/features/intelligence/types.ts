// Intelligence layer API types (advisory-only backend module, staff-only endpoints).
export type IntelligenceCircuitState = 'CLOSED' | 'OPEN'

export interface IntelligenceHealth {
  enabled: boolean
  provider: string
  models: {review_configured: boolean; deep_configured: boolean}
  api_key_configured: boolean | null
  prices_configured: boolean
  budget: {daily_usd: string; spent_today_usd: string}
  circuit_breaker: IntelligenceCircuitState
  limits: {max_input_tokens: number; max_output_tokens: number}
  rows: Record<string, number>
}

export type EpisodeStatus = 'OPEN' | 'CLOSED' | 'EXPIRED'

export interface IntelligenceEpisode {
  id: number
  strategy_key: string
  instance_id: number
  instance_name: string
  strategy_version: number
  instrument: string
  asset_family: 'STOCK' | 'OPTION'
  execution_mode: string
  currency: string
  direction: string
  status: EpisodeStatus
  opened_at: string
  closed_at: string | null
  gross_pnl: string
  commissions: string
  net_pnl: string
  pnl_basis: string
  return_on_risk: string | null
  hold_seconds: number | null
  exit_reason: string
  exit_subtype: string
  data_quality_flags: string[]
  fill_count: number
}

export interface IntelligenceEpisodeLeg {
  symbol: string
  right: string
  strike: string | null
  expiration: string | null
  entry_side: string
  entry_quantity: string
  entry_avg_price: string
  exit_quantity: string
  exit_avg_price: string
  realized_pnl: string
  commission: string
  entry_slippage_bps: string | null
  exit_slippage_bps: string | null
}

export interface IntelligenceEpisodeDetail extends IntelligenceEpisode {
  metrics: Record<string, string | number | boolean | string[]>
  metrics_version: string | null
  evidence_hash: string | null
  legs: IntelligenceEpisodeLeg[]
}

export interface EpisodeFilters {
  status?: string
  currency?: string
  limit?: number
}
