import {queryOptions} from '@tanstack/react-query'
import {request, withQuery} from '../../api/client'
import type {EpisodeFilters, IntelligenceEpisode, IntelligenceEpisodeDetail, IntelligenceHealth, IntelligenceReview, EpisodeLive, OpenEpisodeRow, TradeReport} from './types'

// Kept separate from the trading queries so an intelligence failure can never affect them.
export const intelligenceQueries = {
  health: (enabled = true) => queryOptions({
    queryKey: ['intelligence', 'health'],
    queryFn: () => request<IntelligenceHealth>('intelligence/health/'),
    enabled,
    retry: false,
    refetchInterval: 30_000,
  }),
  episodes: (filters: EpisodeFilters = {}) => queryOptions({
    queryKey: ['intelligence', 'episodes', filters],
    queryFn: () => request<IntelligenceEpisode[]>(withQuery('intelligence/episodes/', {status: filters.status, currency: filters.currency, limit: filters.limit ?? 100})),
    retry: false,
    refetchInterval: 20_000,
  }),
  review: (episodeId?: number | null) => queryOptions({
    queryKey: ['intelligence', 'review', episodeId ?? 'none'],
    queryFn: () => request<IntelligenceReview>(`intelligence/episodes/${episodeId}/review/`),
    enabled: Boolean(episodeId),
    retry: false,
  }),
  openEpisodes: () => queryOptions({
    queryKey: ['intelligence', 'open-episodes'],
    queryFn: () => request<OpenEpisodeRow[]>('intelligence/live/open-episodes/'),
    retry: false,
    refetchInterval: 15_000,
  }),
  live: (episodeId?: number | null) => queryOptions({
    queryKey: ['intelligence', 'live', episodeId ?? 'none'],
    queryFn: () => request<EpisodeLive>(`intelligence/episodes/${episodeId}/live/`),
    enabled: Boolean(episodeId),
    retry: false,
    refetchInterval: 15_000,
  }),
  report: (episodeId?: number | null) => queryOptions({
    queryKey: ['intelligence', 'report', episodeId ?? 'none'],
    queryFn: () => request<TradeReport>(`intelligence/episodes/${episodeId}/report/`),
    enabled: Boolean(episodeId),
    retry: false,
  }),
  episode: (id?: number | null) => queryOptions({
    queryKey: ['intelligence', 'episode', id ?? 'none'],
    queryFn: () => request<IntelligenceEpisodeDetail>(`intelligence/episodes/${id}/`),
    enabled: Boolean(id),
    retry: false,
  }),
}
