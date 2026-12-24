import {queryOptions} from '@tanstack/react-query'
import {mutationOptions, request, withQuery} from '../../api/client'
import type {AgentAction, AgentDailyReport, AgentMessageRow, AgentMode, AgentRow, AgentRunRow, AgentsAttention, AgentsHealth, Outcome} from './types'

// Separate from the trading queries: an agents outage never affects the rest of the terminal.
export const agentQueries = {
  agents: () => queryOptions({queryKey: ['agents', 'list'], queryFn: () => request<AgentRow[]>('agents/'), retry: false, refetchInterval: 5_000}),
  health: () => queryOptions({queryKey: ['agents', 'health'], queryFn: () => request<AgentsHealth>('agents/health/'), retry: false, refetchInterval: 15_000}),
  attention: () => queryOptions({queryKey: ['agents', 'attention'], queryFn: () => request<AgentsAttention>('agents/attention/'), retry: false, refetchInterval: 5_000}),
  actions: (status = '', agent = '') => queryOptions({
    queryKey: ['agents', 'actions', status, agent],
    queryFn: () => request<AgentAction[]>(withQuery('agents/actions/', {status, agent, limit: 100})),
    retry: false, refetchInterval: 10_000,
  }),
  runs: (agent = '') => queryOptions({
    queryKey: ['agents', 'runs', agent],
    queryFn: () => request<AgentRunRow[]>(withQuery('agents/runs/', {agent, with_work: 1, limit: 50})),
    retry: false, refetchInterval: 10_000,
  }),
  run: (id?: number | null) => queryOptions({
    queryKey: ['agents', 'run', id ?? 'none'],
    queryFn: () => request<AgentRunRow>(`agents/runs/${id}/`),
    enabled: Boolean(id), retry: false,
  }),
  messages: (agent = '') => queryOptions({
    queryKey: ['agents', 'messages', agent],
    queryFn: () => request<AgentMessageRow[]>(withQuery('agents/messages/', {agent, limit: 60})),
    retry: false, refetchInterval: 10_000,
  }),
  reports: () => queryOptions({queryKey: ['agents', 'reports'], queryFn: () => request<AgentDailyReport[]>('agents/reports/'), retry: false, staleTime: 60_000}),
}

export const setAgentMode = (name: string, mode: AgentMode) =>
  request<AgentRow>(`agents/${name}/control/`, mutationOptions('POST', {mode}, true))

export const runAgentNow = (name: string) =>
  request<AgentRow>(`agents/${name}/control/`, mutationOptions('POST', {run_now: true}, true))

export const releaseBrake = (name: string) =>
  request<AgentRow>(`agents/${name}/control/`, mutationOptions('POST', {release_brake: true}, true))

export const stopAllAgents = () => request<{agents_switched_off: number}>('agents/stop-all/', mutationOptions('POST', {}, true))

export const decideAction = (id: number, decision: 'approve' | 'reject', note = '') =>
  request<AgentAction>(`agents/actions/${id}/${decision}/`, mutationOptions('POST', {note}, true))

export const relabelOutcome = (id: number, outcome: Outcome, note = '') =>
  request<AgentAction>(`agents/actions/${id}/outcome/`, mutationOptions('POST', {outcome, note}, true))
