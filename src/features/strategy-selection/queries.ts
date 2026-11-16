import {mutationOptions, request, withQuery} from '../../api/client'
import type {LatestResponse, RunWithPayload, RunSummary, SelectionMeta, ShadowResponse} from './types'

// Kept separate from the trading queries: a board failure can never affect them.
export const selectionQueries = {
  meta: () => ({
    queryKey: ['strategy-selection', 'meta'],
    queryFn: () => request<SelectionMeta>('strategy-selection/meta/'),
    staleTime: 60_000,
  }),
  latest: (portfolioId: number | null, polling: boolean) => ({
    queryKey: ['strategy-selection', 'latest', portfolioId ?? 'none'],
    queryFn: () => request<LatestResponse>(withQuery('strategy-selection/runs/latest/', {portfolio_id: portfolioId})),
    enabled: portfolioId !== null,
    refetchInterval: polling ? 3_000 : 60_000,
  }),
  reevaluate: (runId: number | null, stage: number, overrides: Record<string, unknown>, enabled: boolean) => ({
    queryKey: ['strategy-selection', 'reevaluate', runId ?? 'none', stage, JSON.stringify(overrides)],
    queryFn: () => request<RunWithPayload>(`strategy-selection/runs/${runId}/reevaluate/`,
      mutationOptions('POST', {rollout_stage: stage, overrides})),
    enabled: enabled && runId !== null,
    staleTime: Infinity,
    retry: false,
  }),
  shadow: (portfolioId: number | null) => ({
    queryKey: ['strategy-selection', 'shadow', portfolioId ?? 'none'],
    queryFn: () => request<ShadowResponse>(withQuery('strategy-selection/shadow/', {portfolio_id: portfolioId, limit: 300})),
    enabled: portfolioId !== null,
  }),
}

export function requestLiveEvaluation(portfolioId: number, stage: number, overrides: Record<string, unknown>) {
  return request<RunSummary>('strategy-selection/evaluate/',
    mutationOptions('POST', {portfolio_id: portfolioId, rollout_stage: stage, overrides}, true))
}
