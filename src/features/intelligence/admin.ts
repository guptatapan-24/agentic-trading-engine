import {queryOptions} from '@tanstack/react-query'
import {mutationOptions, request} from '../../api/client'
import type {Condition, TrackCount} from '../insights/data'

// The admin sign-in of the Intelligence pages: monitoring only, and separate from the terminal login.
export interface AdminStatus {available: boolean; signed_in: boolean; expires_at: number | null}

export interface UsageRow {
  requests: number
  failures: number
  cost_usd: string
  tokens_in: number
  tokens_out: number
  tokens_thinking: number
}

export interface TradeProblem {code: string; severity: 'SERIOUS' | 'NOTICE'; meaning: string; count: number; episode_ids: number[]}

export interface KnowledgeFinding {type: string; text: string; keys: string[]; by_ai?: boolean}

export interface ArchivedCard {id: number; title: string; shelf: string; reason: string; archived_at: string | null}

export interface KnowledgeOverview {
  enabled: boolean
  shelves: Record<string, {ACTIVE: number; ARCHIVED: number}>
  newest_market_day: string | null
  market_days: number
  last_run: {started_at: string; finished_at: string | null; status: string; steps: Record<string, Record<string, unknown>>; findings: KnowledgeFinding[]; archived: number} | null
  archived: ArchivedCard[]
}

interface Exam {passed: boolean; trained_to: string; weeks: number | null; relative: number | null; right_share: number | null}

export interface PredictionsOverview {
  enabled: boolean
  learning: {
    unlocked: boolean
    conditions: Condition[]
    last_trained: string | null
    method: 'ML' | 'SIMILAR' | 'LONG_RUN'
    track_record: TrackCount
    market_record: TrackCount
    exams: Record<'SIMILARITY' | 'WIN_CHANCE' | 'VOLATILITY', Exam | null>
    replays: {setups: number; trades: number; from: string | null; to: string | null}
  }
  ideas: Record<string, number>
  morning: {enabled: boolean; day: string | null; built_at: string | null; ai_sentences: number | null}
  idea_scoreboard?: {ideas: number; scored: number; worked: number; waiting: number; after_days: number}
  assistant?: {enabled: boolean; taught: number; reports_open: number; reports: {id: number; question: string; answer: string; note: string; page: string; at: string; status: string}[]}
}

export interface DataHealth {
  options: {state: string; message?: string; latest_session?: string | null; missing_sessions?: string[]}
  sources: {name: string; state: string; last_success: string | null; items_total: number}[]
}

export interface AdminMonitor {
  generated_at: string
  enabled: boolean
  ai: {
    provider: string
    connection: string
    models: {review: string; deep: string; fast: string}
    usage: {
      days: number
      requests: number
      cost_usd: string
      requests_without_cost: number
      by_day: (UsageRow & {day: string})[]
      by_model: (UsageRow & {model: string; provider: string})[]
      by_purpose: (UsageRow & {purpose: string})[]
      by_status: Record<string, number>
    }
  }
  operations: {
    reviews_pending: number
    open_episodes: number
    last_model_review_at: string | null
    budget: {daily_usd: string; spent_today_usd: string; alarm: boolean; exhausted: boolean}
  }
  trade_data: {checked: number; clean: number; with_serious_problem: number; problems: TradeProblem[]}
  knowledge: KnowledgeOverview
  predictions: PredictionsOverview
  data: DataHealth
  stored_rows: Record<string, number>
}

export const ADMIN_STATUS_KEY = ['intelligence', 'admin', 'status']
export const ADMIN_MONITOR_KEY = ['intelligence', 'admin', 'monitor']

export const adminQueries = {
  status: () => queryOptions({
    queryKey: ADMIN_STATUS_KEY,
    queryFn: () => request<AdminStatus>('intelligence/admin/status/'),
    retry: false,
    refetchInterval: 300_000,
  }),
  monitor: (enabled: boolean) => queryOptions({
    queryKey: ADMIN_MONITOR_KEY,
    queryFn: () => request<AdminMonitor>('intelligence/admin/monitor/'),
    enabled,
    retry: false,
    refetchInterval: 60_000,
  }),
}

export const adminSignIn = (username: string, password: string) =>
  request<AdminStatus>('intelligence/admin/sign-in/', mutationOptions('POST', {username, password}))

export const restoreCard = (id: number) =>
  request<{id: number; status: string}>(`intelligence/admin/knowledge/${id}/restore/`, mutationOptions('POST', {}, true))

export const adminSignOut = () => request<AdminStatus>('intelligence/admin/sign-out/', mutationOptions('POST'))
