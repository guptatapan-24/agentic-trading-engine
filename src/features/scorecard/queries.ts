import {mutationOptions, request, withQuery} from '../../api/client'
import type {CalendarDay, InstanceDetail, Settings, Summary, TodayRow} from './types'

const BASE = 'scorecard'

export const scorecardQueries = {
  summary: (asOf: string, mode: string) => ({queryKey: ['scorecard', 'summary', asOf, mode],
    queryFn: () => request<Summary>(withQuery(`${BASE}/summary/`, {as_of: asOf, mode})), refetchInterval: 60_000}),
  instance: (key: string | null, asOf: string, mode: string) => ({queryKey: ['scorecard', 'instance', key, asOf, mode],
    queryFn: () => request<InstanceDetail>(withQuery(`${BASE}/instance/${encodeURIComponent(key!)}/`, {as_of: asOf, mode})), enabled: Boolean(key)}),
  today: () => ({queryKey: ['scorecard', 'today'], queryFn: () => request<{date: string; label: string; rows: TodayRow[]}>(`${BASE}/today/`), refetchInterval: 60_000}),
  settings: () => ({queryKey: ['scorecard', 'settings'], queryFn: () => request<{settings: Settings; audit: {key: string; new_value: unknown; actor: string; at: string}[]}>(`${BASE}/settings/`)}),
  calendar: (year: number) => ({queryKey: ['scorecard', 'calendar', year], queryFn: () => request<{year: number; rows: CalendarDay[]}>(withQuery(`${BASE}/calendar/`, {year}))}),
}

export function post<T = unknown>(path: string, payload: Record<string, unknown>) {
  return request<T>(`${BASE}/${path}`, mutationOptions('POST', payload, true))
}

export function downloadUrl(key: string, kind: 'trades' | 'equity', asOf: string, mode: string) {
  const base = (window.__TRADING_ENGINE_CONFIG__?.apiBaseUrl || '/api/v1').replace(/\/$/, '')
  return `${base}/${BASE}/instance/${encodeURIComponent(key)}/${kind}/?format=csv&as_of=${asOf}&mode=${mode}`
}
