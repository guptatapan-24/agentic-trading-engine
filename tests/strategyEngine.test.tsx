import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {StrategyEnginePage} from '../src/features/strategy-engine/StrategyEnginePage'

const status = {
  engine_version: '2.0.0', now: '2026-11-19T10:00:00',
  ibkr: {connected: false, last_error: 'No IBKR gateway session is connected (IBKR Sessions page)'},
  execution_mode: 'DISABLED', execution_mode_problems: [], requested_mode: 'DISABLED', requested_mode_source: 'board',
  kill_switch: false, pause_exits: false, entry_gates: ['Execution mode DISABLED', 'IBKR disconnected'],
  scheduler: {running: true, last_cycle: null, last_monitor: null, last_error: null}, paper_lifecycle_verified: null,
  last_run: {run_id: 'RUN-1', as_of: '2026-11-19T09:55:00', trigger: 'scheduled'}, strategies_registered: 14, rollout_stage: 1,
  alerts: [], data_policy: 'No sample or fallback data. Disconnected = nothing evaluated.',
}
const run = {
  run_id: 'RUN-1', trigger: 'scheduled', as_of: '2026-11-19T09:55:00', engine_version: '2.0.0', connected: false, spot: null,
  inputs: {ibkr: {name: 'IBKR connection', available: false, as_of: null, source: '', note: 'Not connected: no market, account or order data'}},
  account: null, config: {version: 'ffe-config-2.0.0', rollout_stage: 1},
  regime: {as_of: '2026-11-19T09:55:00', observed: 'UNCERTAIN', confirmed: 'UNCERTAIN', confidence: 0, vol_state: null, transition: false,
    pending_regime: null, pending_count: 0, confirmation_needed: 2, counted: true, trigger: 'scheduled', dimensions: {}, evidence: ['IBKR not connected'],
    conflicts: [], data_freshness: {}, legacy_regime: 'UNCLASSIFIED', data_uncertain: true},
  execution: {mode: 'DISABLED', entry_gates: ['Execution mode DISABLED', 'IBKR disconnected']},
  strategies: {fixed_weight_rebalance: {id: 'fixed_weight_rebalance', name: 'Fixed-Weight Rebalance', family: 'ALLOCATION', mode: 'SHADOW',
    regime_fit: {fit: 'SUITABLE', score: 1, reason: ''}, missing_inputs: [], signal: false, signal_checks: [], opportunities: [],
    explanation: 'IBKR disconnected: not evaluated'}},
  execution_queue: [], budget_nlv: null, lot_size: null, order_lot: null,
}

function mockApi(overrides: Record<string, unknown> = {}) {
  const calls: {path: string; method: string; headers: Headers}[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname
    calls.push({path, method: init?.method ?? 'GET', headers: new Headers(init?.headers)})
    const ok = (data: unknown) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}))
    for (const [k, v] of Object.entries(overrides)) if (path.endsWith(k)) return ok(v)
    if (path.endsWith('/strategy-engine/status')) return ok(status)
    if (path.endsWith('/strategy-engine/run')) return ok(run)
    if (path.endsWith('/strategy-engine/regime')) return ok({current: run.regime, history: [], transitions: [], regimes: ['RANGE_BOUND', 'UNCERTAIN'], families: {},
      hysteresis_rule: 'A new regime must be observed on 2 consecutive scheduled in-session evaluations.',
      matrix: {iron_condor: {name: 'Iron Condor', family: 'PREMIUM_SELLING', suitable: ['RANGE_BOUND'], conditional: [], unsuitable: ['UNCERTAIN']}}})
    if (path.endsWith('/strategy-engine/execution')) return ok({orders: [], decisions: [], fills: [], alerts: []})
    return ok({})
  }))
  return calls
}

function wrap(route: string) {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[route]}><StrategyEnginePage /></MemoryRouter></QueryClientProvider>)
}

afterEach(() => vi.unstubAllGlobals())

test('disconnected state: red banner, UNCERTAIN, DISABLED, every gate closed, nothing evaluated', async () => {
  mockApi()
  wrap('/strategy-engine')
  expect(await screen.findByText('IBKR is not connected.')).toBeInTheDocument()
  expect(screen.getByText('IBKR DISCONNECTED')).toBeInTheDocument()
  expect(screen.getByText('EXECUTION DISABLED')).toBeInTheDocument()
  expect(await screen.findByText('UNCERTAIN')).toBeInTheDocument()
  expect(screen.getByText('IBKR disconnected')).toBeInTheDocument()
  expect(screen.getByText('Execution mode DISABLED')).toBeInTheDocument()
  expect(screen.getByText(/IBKR disconnected: not evaluated/)).toBeInTheDocument()
})

test('tabs are deep-linkable and the regime matrix outlines the current regime', async () => {
  mockApi()
  wrap('/strategy-engine?tab=regime')
  const cell = await screen.findByText('Iron Condor')
  const row = cell.closest('tr') as HTMLElement
  expect(within(row).getByText('●')).toBeInTheDocument()
  expect(screen.getByText(/2 consecutive scheduled in-session evaluations/)).toBeInTheDocument()
})

test('requested mode that cannot activate shows the amber reasons', async () => {
  mockApi({'/strategy-engine/status': {...status, requested_mode: 'LIVE', execution_mode_problems: ['LIVE requires FINFLOCK_ALLOW_LIVE=YES']}})
  wrap('/strategy-engine')
  expect(await screen.findByText(/Requested mode LIVE is not active/)).toBeInTheDocument()
  expect(screen.getByText(/LIVE requires FINFLOCK_ALLOW_LIVE=YES/)).toBeInTheDocument()
})

test('flatten needs the typed word and is sent with an Idempotency-Key', async () => {
  const calls = mockApi()
  wrap('/strategy-engine?tab=exec')
  await userEvent.click(await screen.findByRole('button', {name: 'Emergency flatten'}))
  const confirm = screen.getByRole('button', {name: 'Confirm'})
  expect(confirm).toBeDisabled()
  await userEvent.type(screen.getByLabelText(/Type FLATTEN to confirm/), 'FLATTEN')
  await userEvent.click(confirm)
  const sent = calls.find((c) => c.path.endsWith('/strategy-engine/control/flatten/') || c.path.endsWith('/strategy-engine/control/flatten'))
  expect(sent?.method).toBe('POST')
  expect(sent?.headers.get('Idempotency-Key')).toBeTruthy()
})
