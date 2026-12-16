import type {ReactNode} from 'react'
import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, waitFor, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, describe, expect, test, vi} from 'vitest'
import {AgentsPage, ApprovalList, riskTone} from './AgentsPage'
import type {AgentAction} from './types'

function wrap(node: ReactNode) {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  return render(<QueryClientProvider client={client}><MemoryRouter>{node}</MemoryRouter></QueryClientProvider>)
}

const ok = (data: unknown) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}), {status: 200})

const agentRow = (name: string, title: string, mode = 'PROPOSE') => ({
  name, title, mode, status: 'IDLE', wake_requested: false, wake_reason: '', last_run_at: null, last_finished_at: null,
  last_error: '', run_count: 0, restart_count: 0, interval_seconds: 20, open_situations: 1, pending_actions: 0, unread_messages: 0,
})

const action: AgentAction = {
  id: 7, agent: 'risk', tool: 'flatten_strategy', risk_level: 'HIGH', status: 'PROPOSED', target: 'AAPL SMA (#3, AAPL)',
  reason: 'open trade at 95% of max loss', blocked_reason: '', portfolio_id: 1, strategy_instance_id: 3, decided_by: '',
  decided_at: null, decision_note: '', created_at: '2026-12-16T05:00:00Z', executed_at: null, expires_at: null, run_id: 1,
}

afterEach(() => vi.unstubAllGlobals())

describe('agents page', () => {
  test('risk tones', () => {
    expect(riskTone('HIGH')).toBe('critical')
    expect(riskTone('MEDIUM')).toBe('warning')
    expect(riskTone('LOW')).toBe('neutral')
  })

  test('approving sends an idempotent POST with the note', async () => {
    const fetchMock = vi.fn(async () => ok({...action, status: 'EXECUTED'}))
    vi.stubGlobal('fetch', fetchMock)
    wrap(<ApprovalList actions={[action]} />)
    expect(screen.getByText('flatten strategy')).toBeInTheDocument()
    await userEvent.type(screen.getByLabelText('Note for action 7'), 'go ahead')
    await userEvent.click(screen.getByRole('button', {name: /Approve/}))
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toContain('agents/actions/7/approve')
    expect(JSON.parse(String(init.body))).toEqual({note: 'go ahead'})
    expect(new Headers(init.headers).get('Idempotency-Key')).toBeTruthy()
  })

  test('shows every agent with its mode and changes a mode', async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url.includes('agents/health')) return ok({enabled: true, paper_only: true, reasoning_available: true, late_agents: [], trading_portfolios: [], pending_actions: 0})
      if (url.includes('/control/')) return ok(agentRow('risk', 'Risk agent', 'AUTO'))
      if (url.match(/agents\/?$/) || url.endsWith('agents')) return ok([agentRow('execution', 'Execution agent'), agentRow('risk', 'Risk agent')])
      return ok([])
    })
    vi.stubGlobal('fetch', fetchMock)
    wrap(<AgentsPage />)
    const card = await screen.findByRole('article', {name: 'Risk agent'})
    expect(within(card).getByRole('radio', {name: 'Propose'})).toHaveAttribute('aria-checked', 'true')
    await userEvent.click(within(card).getByRole('radio', {name: 'Auto'}))
    await waitFor(() => expect(fetchMock.mock.calls.some(([u]) => String(u).includes('agents/risk/control'))).toBe(true))
    expect(screen.getByText('Nothing waiting for you')).toBeInTheDocument()
  })
})
