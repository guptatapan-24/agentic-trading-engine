import {mutationOptions, request, withQuery} from '../../api/client'
import type {ConfigResponse, DecisionRow, EngineStatus, Fill, GatewaySessionRow, Order, PortfolioResponse, RegimeResponse, Run,
  StrategyDescription, Alert} from './types'

const BASE = 'strategy-engine'

// Kept separate from the trading queries: an engine API failure never affects the other screens.
export const engineQueries = {
  status: () => ({queryKey: ['strategy-engine', 'status'], queryFn: () => request<EngineStatus>(`${BASE}/status/`), refetchInterval: 10_000}),
  run: () => ({queryKey: ['strategy-engine', 'run'], queryFn: () => request<Run | null>(`${BASE}/run/`).catch(() => null), refetchInterval: 30_000}),
  regime: () => ({queryKey: ['strategy-engine', 'regime'], queryFn: () => request<RegimeResponse>(`${BASE}/regime/`), refetchInterval: 60_000}),
  strategies: () => ({queryKey: ['strategy-engine', 'strategies'], queryFn: () => request<{families: Record<string, string>; strategies: StrategyDescription[]}>(`${BASE}/strategies/`), refetchInterval: 60_000}),
  execution: (outcome: string) => ({queryKey: ['strategy-engine', 'execution', outcome],
    queryFn: () => request<{orders: Order[]; decisions: DecisionRow[]; fills: Fill[]; alerts: Alert[]}>(withQuery(`${BASE}/execution/`, {outcome})),
    refetchInterval: 15_000}),
  portfolio: () => ({queryKey: ['strategy-engine', 'portfolio'], queryFn: () => request<PortfolioResponse>(`${BASE}/portfolio/`), refetchInterval: 30_000}),
  config: () => ({queryKey: ['strategy-engine', 'config'], queryFn: () => request<ConfigResponse>(`${BASE}/config/`), staleTime: 60_000}),
  sessions: () => ({queryKey: ['strategy-engine', 'sessions'], queryFn: () => request<{sessions: GatewaySessionRow[]; selected: string | null}>(`${BASE}/sessions/`)}),
}

export function control<T = unknown>(path: string, payload: Record<string, unknown> = {}) {
  return request<T>(`${BASE}/${path}`, mutationOptions('POST', payload, true))
}
