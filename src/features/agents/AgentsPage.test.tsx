import type {ReactNode} from 'react'
import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, waitFor, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, describe, expect, test, vi} from 'vitest'
import {AgentsPage, ApprovalList, NeedsPerson, everyLabel, outcomeTone, riskTone} from './AgentsPage'
import type {AgentAction, AgentSituationRow} from './types'

function wrap(node: ReactNode) {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  return render(<QueryClientProvider client={client}><MemoryRouter>{node}</MemoryRouter></QueryClientProvider>)
}

const ok = (data: unknown) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}), {status: 200})

const agentRow = (name: string, title: string, mode = 'OBSERVE') => ({
  name, title, mode, status: 'IDLE', wake_requested: false, wake_reason: '', last_run_at: null, last_finished_at: null,
  last_error: '', run_count: 0, restart_count: 0, interval_seconds: 20, open_situations: 1, pending_actions: 0, unread_messages: 0,
})

const health = (canApprove: boolean) => ({
  enabled: true, market_phase: 'SESSION', reasoning_available: true, can_approve: canApprove, agents: {}, late_agents: [],
  live_agents: [], llm_spent_today_usd: 0.12, llm_budget_usd: 0, pending_actions: 0,
})

const action: AgentAction = {
  id: 7, agent: 'coordinator', tool: 'pause_strategy', risk_level: 'MEDIUM', status: 'PROPOSED', target: 'AAPL SMA (#3)',
  target_key: 'strategy:3', reason: 'two agents report problems', blocked_reason: '', portfolio_id: 1, strategy_instance_id: 3,
  decided_by: '', decided_at: null, decision_note: '', created_at: '2026-12-16T05:00:00Z', executed_at: null, expires_at: null,
  run_id: 1, outcome: 'PENDING', outcome_detail: {}, outcome_checked_at: null,
}

const login: AgentSituationRow = {
  id: 1, agent: 'operations', key: 'login:1:2026-12-22', kind: 'zerodha_login_needed', severity: 'CRITICAL',
  title: 'Zerodha login needed (page)', status: 'HANDLED', needs_person: true, facts: {}, portfolio_id: null,
  strategy_instance_id: null, first_seen: '2026-12-22T03:00:00Z', last_seen: '2026-12-22T03:40:00Z',
}

function api(canApprove: boolean) {
  return vi.fn(async (url: string) => {
    if (url.includes('agents/health')) return ok(health(canApprove))
    if (url.includes('agents/attention')) return ok({needs_person: [login], approvals: []})
    if (url.includes('/control/')) return ok(agentRow('execution', 'Execution agent', 'AUTO'))
    if (url.match(/agents\/?(\?.*)?$/)) return ok([agentRow('coordinator', 'Coordinator agent'), agentRow('operations', 'Operations agent'), agentRow('execution', 'Execution agent')])
    return ok([])
  })
}

afterEach(() => vi.unstubAllGlobals())

describe('agents page', () => {
  test('tones and intervals', () => {
    expect(riskTone('HIGH')).toBe('critical')
    expect(riskTone('MEDIUM')).toBe('warning')
    expect(outcomeTone('HELPED')).toBe('positive')
    expect(outcomeTone('HURT')).toBe('critical')
    expect(everyLabel(20)).toBe('every 20 s')
    expect(everyLabel(300)).toBe('every 5 min')
    expect(everyLabel(null)).toBe('only when woken')
  })

  test('approving sends an idempotent POST with the note', async () => {
    const fetchMock = vi.fn(async () => ok({...action, status: 'EXECUTED'}))
    vi.stubGlobal('fetch', fetchMock)
    wrap(<ApprovalList actions={[action]} canApprove />)
    expect(screen.getByText('pause strategy')).toBeInTheDocument()
    await userEvent.type(screen.getByLabelText('Note for action 7'), 'go ahead')
    await userEvent.click(screen.getByRole('button', {name: /Approve/}))
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toContain('agents/actions/7/approve')
    expect(JSON.parse(String(init.body))).toEqual({note: 'go ahead'})
    expect(new Headers(init.headers).get('Idempotency-Key')).toBeTruthy()
  })

  test('a viewer cannot approve', () => {
    wrap(<ApprovalList actions={[action]} canApprove={false} />)
    expect(screen.queryByRole('button', {name: /Approve/})).not.toBeInTheDocument()
    expect(screen.getByText('Only an agent approver can decide this.')).toBeInTheDocument()
  })

  test('lists what needs a person', () => {
    wrap(<NeedsPerson rows={[login]} />)
    expect(screen.getByText('Zerodha login needed (page)')).toBeInTheDocument()
  })

  test('an approver changes a mode', async () => {
    const fetchMock = api(true)
    vi.stubGlobal('fetch', fetchMock)
    wrap(<AgentsPage />)
    const card = await screen.findByRole('article', {name: 'Execution agent'})
    expect(within(card).getByRole('radio', {name: 'Observe'})).toHaveAttribute('aria-checked', 'true')
    await waitFor(() => expect(within(card).getByRole('radio', {name: 'Auto'})).toBeEnabled())
    await userEvent.click(within(card).getByRole('radio', {name: 'Auto'}))
    await waitFor(() => expect(fetchMock.mock.calls.some(([u]) => String(u).includes('agents/execution/control'))).toBe(true))
    expect(await screen.findByText('Zerodha login needed (page)')).toBeInTheDocument()
    expect(screen.getByRole('button', {name: /Stop all agents/})).toBeInTheDocument()
  })

  test('a viewer sees the agents but cannot change them', async () => {
    vi.stubGlobal('fetch', api(false))
    wrap(<AgentsPage />)
    const card = await screen.findByRole('article', {name: 'Operations agent'})
    await screen.findByText(/Changing modes and approving actions needs an agent approver/)
    expect(within(card).getByRole('radio', {name: 'Auto'})).toBeDisabled()
    expect(screen.queryByRole('button', {name: /Stop all agents/})).not.toBeInTheDocument()
  })
})
