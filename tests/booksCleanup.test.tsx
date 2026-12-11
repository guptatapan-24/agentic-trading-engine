import {render, screen} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {afterEach, expect, test, vi} from 'vitest'

import {BooksCleanupDialog, type BooksCleanupPlan} from '../src/features/strategies/BooksCleanupDialog'

const plan: BooksCleanupPlan = {
  portfolio_id: 7, broker_positions_as_of: '2026-12-11T04:00:00Z', enabled_strategies: [], affected_strategy_ids: [3],
  positions: [{strategy_id: 3, strategy: 'Put credit spread', instrument_id: 9, symbol: 'NIFTY26DEC25900PE', quantity: '-65', average_cost: '111.2', broker_quantity: '0'}],
  orders: [{id: 1, internal_id: 'ee3db0cb12345', side: 'BUY', quantity: '65', symbol: 'NIFTY26DEC25900PE', status: 'CANCEL_PENDING'}],
  fingerprint: 'abc123', blockers: [], can_apply: true,
}

afterEach(() => vi.unstubAllGlobals())

function setup(preview: BooksCleanupPlan) {
  const calls: {method: string; body: unknown}[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const method = init?.method || 'GET'
    calls.push({method, body: init?.body ? JSON.parse(String(init.body)) : null})
    expect(new URL(input, 'http://localhost').pathname).toMatch(/portfolios\/7\/books-cleanup\/?$/)
    const data = method === 'POST' ? {...preview, voided_positions: 1, closed_orders: 1, measured_from: '2026-12-11'} : preview
    return new Response(JSON.stringify({ok: true, data, error: null, meta: {}}))
  }))
  render(<QueryClientProvider client={new QueryClient({defaultOptions: {queries: {retry: false}}})}>
    <BooksCleanupDialog portfolioId={7} open onClose={() => undefined} />
  </QueryClientProvider>)
  return calls
}

test('shows what will be closed and applies exactly the previewed plan', async () => {
  const calls = setup(plan)
  expect(await screen.findByText(/Put credit spread: NIFTY26DEC25900PE -65 at 111.2/)).toBeInTheDocument()
  expect(screen.getByText(/ee3db0cb12 BUY 65/)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', {name: 'Confirm clean-up'}))
  expect(await screen.findByText(/1 positions closed, 1 orders closed/)).toBeInTheDocument()
  expect(calls.filter((call) => call.method === 'POST')).toEqual([{method: 'POST', body: {fingerprint: 'abc123'}}])
})

test('cannot confirm while a strategy is still on', async () => {
  setup({...plan, enabled_strategies: ['Iron condor'], can_apply: false, blockers: ['Pause every strategy of this portfolio first. Still on: Iron condor.']})
  expect(await screen.findByRole('alert')).toHaveTextContent('Still on: Iron condor')
  expect(screen.getByRole('button', {name: 'Confirm clean-up'})).toBeDisabled()
})
