import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, waitFor} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {FactCard} from './cards'

afterEach(() => vi.unstubAllGlobals())

const card = {id: 'F1', kind: 'approvals', lookup: 'agent_approvals', title: 'Agent actions waiting for you', as_of: '2026-12-18T05:30:00Z',
  source: 'Agents', link: '/agents', data: {pending: [{id: 7, agent: 'risk', tool: 'flatten_strategy', risk: 'HIGH', target: 'NIFTY condor (#3)',
    reason: 'open loss 92% of max loss', proposed_at: '2026-12-18T05:29:00Z'}]}}

test('an approval card sends the person\'s decision to the agents API', async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ok: true, data: {id: 7, status: 'VERIFIED'}, error: null, meta: {}}), {status: 200}))
  vi.stubGlobal('fetch', fetchMock)
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><FactCard card={card} /></MemoryRouter></QueryClientProvider>)
  expect(screen.getByText('risk: flatten strategy')).toBeInTheDocument()
  await userEvent.setup().click(screen.getByRole('button', {name: 'Approve'}))
  await waitFor(() => expect(fetchMock.mock.calls.some(([u]) => String(u).includes('agents/actions/7/approve'))).toBe(true))
  expect(await screen.findByText('Approved: VERIFIED')).toBeInTheDocument()
})

test('agents card lists each agent with its mode', () => {
  const agents = {...card, id: 'F2', kind: 'agents', lookup: 'agents', title: 'Agents', data: {agents: [
    {agent: 'trader', title: 'Trader agent', mode: 'OBSERVE', status: 'IDLE', brake: false, waiting_for_approval: 2, last_run: null}], recent_actions: []}}
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><FactCard card={agents} /></MemoryRouter></QueryClientProvider>)
  expect(screen.getByText('Trader agent')).toBeInTheDocument()
  expect(screen.getByText(/OBSERVE · 2 to approve/)).toBeInTheDocument()
})
