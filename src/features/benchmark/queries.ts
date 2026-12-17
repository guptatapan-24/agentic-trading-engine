import {request, withQuery} from '../../api/client'
import type {BenchmarkDetail, BenchmarkSummary, IndexTrade, Peer} from './types'

const BASE = 'scorecard/benchmark'

export const benchmarkQueries = {
  summary: (asOf: string, mode: string) => ({queryKey: ['scorecard', 'benchmark', 'summary', asOf, mode],
    queryFn: () => request<BenchmarkSummary>(withQuery(`${BASE}/summary/`, {as_of: asOf, mode})), refetchInterval: 60_000}),
  instance: (key: string | null, asOf: string, mode: string) => ({queryKey: ['scorecard', 'benchmark', 'instance', key, asOf, mode],
    queryFn: () => request<BenchmarkDetail>(withQuery(`${BASE}/instance/${encodeURIComponent(key!)}/`, {as_of: asOf, mode})),
    enabled: Boolean(key)}),
  peers: () => ({queryKey: ['scorecard', 'benchmark', 'peers'], queryFn: () => request<{peers: Peer[]}>(`${BASE}/peers/`)}),
  indexTrades: (key: string) => ({queryKey: ['scorecard', 'benchmark', 'indices', key],
    queryFn: () => request<{trades?: IndexTrade[]}>(withQuery(`${BASE}/indices/`, {key}))}),
}
