import {queryOptions} from '@tanstack/react-query'
import {request} from '../../api/client'
import type {IntelligenceHealth} from './types'

// Kept separate from the trading queries so an intelligence failure can never affect them.
export const intelligenceQueries = {
  health: (enabled = true) => queryOptions({
    queryKey: ['intelligence', 'health'],
    queryFn: () => request<IntelligenceHealth>('intelligence/health/'),
    enabled,
    retry: false,
    refetchInterval: 30_000,
  }),
}
