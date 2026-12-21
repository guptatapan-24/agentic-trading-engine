import {queryOptions} from '@tanstack/react-query'
import {ApiError, mutationOptions, request} from '../../api/client'

export interface Forecast {
  status: 'RANGE' | 'NOT_ENOUGH'
  low?: number | null
  middle?: number | null
  high?: number | null
  chance_positive?: number | null
  chance_no_result?: number | null
  confidence?: 'LOW' | 'MEDIUM' | 'HIGH' | null
  currency?: string | null
  trades?: number | null
  needed?: number | null
  source?: 'REPLAY' | 'REAL' | null
  real_trades?: number | null
  replay_trades?: number | null
  differs?: string[] | null
  largest_loss?: number | null
  lots?: number | null
  note?: string | null
}

export interface StrategyOutlook {
  id: number
  name: string
  type: string
  on: boolean
  mode: string
  link: string
  fit: 'SUITS' | 'DOES_NOT_SUIT' | 'NOT_SURE' | null
  fit_text: string
  fit_evidence: {trades: number; weeks: number; win_rate: number; average_return: number} | null
  forecast: Forecast
}

export interface Warning {level: 'SERIOUS' | 'NOTE'; text: string; link: string}

export interface Idea {
  id: number
  day: string
  kind: 'CREATE' | 'REVIEW' | 'DECAY' | 'SETTING'
  title: string
  why: string
  risk: string
  evidence: Record<string, unknown>
  link: string
  status: 'NEW' | 'FOLLOWED' | 'DISMISSED'
}

export interface MarketPicture {
  available: boolean
  day?: string
  type?: string
  type_code?: string
  close?: number
  change_pct?: number | null
  numbers?: Record<string, number>
  type_changed?: boolean
  missing_sessions?: number
}

export interface MarketRange {
  status: 'RANGE' | 'NOT_ENOUGH'
  last_close?: number
  low?: number
  middle?: number
  high?: number
  confidence?: string
  volatility_pct?: number
  stretches?: number
}

export interface InsightContent {
  house_rules?: string[]
  day: string
  text: {headline: string; market: string; week: string; yesterday: string}
  market: MarketPicture
  strategies: StrategyOutlook[]
  week: {range: MarketRange; events: {at: string; event: string; region: string}[]}
  today?: {range: MarketRange; text: string}
  open_trades: number
  ideas: Idea[]
  attention: Warning[]
}

export interface Morning extends Partial<InsightContent> {
  available: boolean
  is_today?: boolean
  built_at?: string
  written_by_ai?: boolean
}

export interface Condition {
  key: string
  label: string
  passed: boolean
  have?: number
  need?: number
  weeks?: number
  weeks_needed?: number
  exam_weeks?: number
}

export interface TrackCount {forecasts: number; right: number; weeks: number; expected_share: number}

export interface IdeaScore {ideas: number; followed: number; dismissed: number; scored: number; worked: number; waiting: number; after_days: number}

export interface Insights extends InsightContent {
  track_record: {strategies: TrackCount; market: TrackCount; ideas?: IdeaScore}
  learning: {unlocked: boolean; conditions: Condition[]; last_trained: string | null; method: string}
}

export const INSIGHTS_KEY = ['intelligence', 'insights']
export const switchedOff = (error: unknown) => error instanceof ApiError && error.status === 503
const retry = (count: number, error: unknown) => !switchedOff(error) && count < 2

export const insightQueries = {
  insights: () => queryOptions({queryKey: INSIGHTS_KEY, queryFn: () => request<Insights>('intelligence/insights/'), refetchInterval: 120_000, retry}),
  // Switched off on the server means: no pop-up and no bar, quietly.
  morning: () => queryOptions({queryKey: ['intelligence', 'morning'], queryFn: () => request<Morning>('intelligence/morning/'), refetchInterval: 300_000, retry}),
}

export const decideIdea = ({id, status}: {id: number; status: 'FOLLOWED' | 'DISMISSED'}) =>
  request<Idea>(`intelligence/predictions/ideas/${id}/decide/`, mutationOptions('POST', {status}, true))
