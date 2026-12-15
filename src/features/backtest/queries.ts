import {mutationOptions, request} from '../../api/client'
import type {BacktestDefaults, BacktestEquityPoint, BacktestRun, BacktestTrade, LiveComparison, NightlyCheck} from './types'

const BASE = 'backtest'
const isActive = (run?: BacktestRun) => run?.status === 'QUEUED' || run?.status === 'RUNNING'

export const backtestQueries = {
  defaults: (instanceId: number) => ({
    queryKey: ['backtest', 'defaults', instanceId],
    queryFn: () => request<BacktestDefaults>(`${BASE}/instances/${instanceId}/defaults/`),
    staleTime: 5 * 60_000,
  }),
  runs: (instanceId: number) => ({
    queryKey: ['backtest', 'runs', instanceId],
    queryFn: () => request<BacktestRun[]>(`${BASE}/instances/${instanceId}/runs/`),
    refetchInterval: (query: {state: {data?: BacktestRun[]}}) => (query.state.data?.some(isActive) ? 3_000 : false),
  }),
  run: (runId: number | null) => ({
    queryKey: ['backtest', 'run', runId],
    queryFn: () => request<BacktestRun>(`${BASE}/runs/${runId}/`),
    enabled: runId !== null,
    refetchInterval: (query: {state: {data?: BacktestRun}}) => (isActive(query.state.data) ? 3_000 : false),
  }),
  trades: (runId: number | null, done: boolean) => ({
    queryKey: ['backtest', 'trades', runId],
    queryFn: () => request<BacktestTrade[]>(`${BASE}/runs/${runId}/trades/`),
    enabled: runId !== null && done,
  }),
  equity: (runId: number | null, done: boolean) => ({
    queryKey: ['backtest', 'equity', runId],
    queryFn: () => request<BacktestEquityPoint[]>(`${BASE}/runs/${runId}/equity/`),
    enabled: runId !== null && done,
  }),
  liveComparison: (runId: number | null, done: boolean) => ({
    queryKey: ['backtest', 'live', runId],
    queryFn: () => request<LiveComparison>(`${BASE}/runs/${runId}/live-comparison/`),
    enabled: runId !== null && done,
  }),
  nightly: (instanceId: number) => ({
    queryKey: ['backtest', 'nightly', instanceId],
    queryFn: () => request<NightlyCheck[]>(`${BASE}/instances/${instanceId}/nightly/`),
  }),
}

export function startBacktest(instanceId: number, payload: Record<string, unknown>) {
  return request<BacktestRun>(`${BASE}/instances/${instanceId}/runs/`, mutationOptions('POST', payload, true))
}
