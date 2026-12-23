import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import type {StrategyInstance} from '../src/api/types'
import {BacktestTab} from '../src/features/backtest/BacktestTab'

// Shapes and figures of the real run of instance 26 (RPS Options Auto Selector, 3 Sep 2025 – 22 Dec 2026, ₹1,00,000)
// served by the backend's runs/<id>/, trades/ and equity/ routes after the capital-needed change.
const capital = {
  source: 'scenario-model', required_deposit: '181801.62', recommended_deposit: '199981.78',
  binding_at: '2026-12-15T09:15:00+05:30', binding_reason: 'expiry-day open (ELM +2%)', peak_blocked: '163583.65',
  return_on_recommended_pct: -24.15, starting_capital: '100000.00', lots: '1', lots_fit_starting_capital: 0,
  sessions_short: 112, planner_net_pnl: '-45990.45', sessions_without_previous_close: 1,
}
const summary = {
  trades: 2, wins: 1, win_rate: 50, net_pnl: '-48300.74', return_pct: -48.3, max_drawdown: '52000.00', charges: '9000.00',
  gross_pnl: '-39300.74', sessions_replayed: 322, decision_funnel: {}, exit_reasons: {}, open_at_end: true,
}
const run = (extra: Record<string, unknown> = {}) => ({
  id: 7, kind: 'MANUAL', status: 'DONE', strategy_key: 'RPS_OPTIONS_AUTO_SELECTOR', timeframe: '5m', version_number: 1,
  date_from: '2025-09-03', date_to: '2026-12-22', cost_multiplier: '1.00', starting_capital: '100000.00', progress: 100,
  sessions_total: 322, sessions_done: 322, error: '', created_at: '2026-12-23T12:00:00Z', finished_at: '2026-12-23T12:05:00Z',
  headline: {trades: 2, win_rate: 50, net_pnl: '-48300.74', return_pct: -48.3, max_drawdown: '52000.00', charges: '9000.00'},
  summary: {...summary, capital}, assumptions: {margin: {enforced: false, use: 'reported only', safety_buffer_pct: 10}}, warnings: [],
  ...extra,
})
const trade = (sequence: number, margin: Record<string, unknown>) => ({
  sequence, structure: 'IRON_BUTTERFLY', expiry: '2025-10-07', opened_at: '2025-10-03T09:20:00+05:30',
  closed_at: '2025-10-06T14:45:00+05:30', exit_reason: 'HARD_STOP', lots: 1, entry: {}, legs: [], entry_credit: '9000.00',
  max_loss: null, gross_pnl: '-1000.00', charges: '150.00', net_pnl: '-1150.00', margin,
})
// As served: the per-trade margin values are JSON numbers.
const tradeMargin = {
  source: 'scenario-model', at: '2025-10-03T09:20:00+05:30', span: 41234.56, exposure: 74560.2, expiry_day_elm: 0,
  blocked: 115794.76, premium_paid: 2000, premium_received: 11000, entry_cash_hedge_first: 118200.1,
  expiry_day_addon: 37280.1, peak_blocked_while_open: 155172.73, peak_at: '2025-10-07T09:15:00+05:30',
}
const equity = [
  {session_date: '2026-12-12', equity: '60000.00', realised_net: '-40000.00', open_pnl: '0', charges: '8000', margin_blocked: '120000.00', deposit_needed: '160000.00'},
  {session_date: '2026-12-15', equity: '58000.00', realised_net: '-40000.00', open_pnl: '-2000', charges: '8100', margin_blocked: '163583.65', deposit_needed: '181801.62'},
]

function envelope(data: unknown) {
  return new Response(JSON.stringify({ok: true, data, error: null, meta: {}}), {status: 200, headers: {'Content-Type': 'application/json'}})
}

function show({detail = run(), trades = [trade(1, tradeMargin)], points = equity}: {detail?: unknown; trades?: unknown[]; points?: unknown[]} = {}) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input).replace(/\/+$/, '')
    if (url.endsWith('/instances/26/defaults')) return envelope({supported: true, strategy_key: 'RPS_OPTIONS_AUTO_SELECTOR', timeframe: '5m', version: 1, default_capital: '100000', history_from: '2025-09-03', history_to: '2026-12-22', history_available: true})
    if (url.endsWith('/instances/26/runs')) return envelope([detail])
    if (url.endsWith('/runs/7/trades')) return envelope(trades)
    if (url.endsWith('/runs/7/equity')) return envelope(points)
    if (url.endsWith('/runs/7/live-comparison')) return envelope({live_entries: 0})
    if (url.endsWith('/runs/7')) return envelope(detail)
    if (url.endsWith('/instances/26/nightly')) return envelope([])
    return envelope(null)
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><BacktestTab strategy={{id: 26, name: 'RPS Options Auto Selector'} as StrategyInstance} /></MemoryRouter></QueryClientProvider>)
}

afterEach(() => vi.unstubAllGlobals())

test('shows the capital needed with the required deposit and the binding moment', async () => {
  show()
  const metric = (await screen.findByText('Capital needed')).closest('.bt-metric') as HTMLElement
  expect(metric).toHaveTextContent('₹1,99,982')
  expect(metric).toHaveTextContent('needs ₹1,81,802 at the peak')
  expect(metric).toHaveTextContent('15 Dec 2026, 09:15')
})

test('shows the return on the capital needed next to the return on starting capital', async () => {
  show()
  const metric = (await screen.findByText('Net P&L')).closest('.bt-metric') as HTMLElement
  expect(metric).toHaveTextContent('-48.3% of ₹1,00,000')
  expect(metric).toHaveTextContent('-24.15% of the capital needed')
})

test('says when the starting capital would have run short', async () => {
  show()
  expect(await screen.findByText(/would have run short/)).toHaveTextContent(
    'Your ₹1,00,000 would have run short on 112 of 322 sessions; the binding moment was 15 Dec 2026, 09:15, expiry-day margin at the open.')
})

test('says nothing about a shortfall when the starting capital covered every session', async () => {
  show({detail: run({summary: {...summary, capital: {...capital, sessions_short: 0}}})})
  await screen.findByText('Capital needed')
  expect(screen.queryByText(/would have run short/)).not.toBeInTheDocument()
})

test('a run without a capital report shows no capital metric', async () => {
  show({detail: run({summary}), trades: [trade(1, {})], points: equity.map(({margin_blocked: _m, deposit_needed: _d, ...point}) => ({...point, margin_blocked: null, deposit_needed: null}))})
  await screen.findByText('Net P&L')
  expect(screen.queryByText('Capital needed')).not.toBeInTheDocument()
  expect(screen.queryByText(/of the capital needed/)).not.toBeInTheDocument()
  expect(screen.queryByTestId('bt-deposit-line')).not.toBeInTheDocument()
})

test('draws the deposit needed as a step line on the equity chart', async () => {
  show()
  const line = await screen.findByTestId('bt-deposit-line')
  // One horizontal run per session, joined by vertical steps.
  expect(line.getAttribute('d')).toMatch(/^M[\d.]+,[\d.]+ H[\d.]+ V[\d.]+ H[\d.]+$/)
  expect(screen.getByText('Deposit needed')).toBeInTheDocument()
})

test('the trades table shows the margin at entry and the detail shows the breakdown', async () => {
  show({trades: [trade(1, tradeMargin), trade(2, {})]})
  await userEvent.click(await screen.findByRole('tab', {name: /Trades/}))
  const table = await screen.findByRole('table')
  expect(within(table).getByRole('columnheader', {name: 'Margin at entry'})).toBeInTheDocument()
  const [, first, second] = within(table).getAllByRole('row')
  expect(first).toHaveTextContent('₹1,15,795')
  expect(second).toHaveTextContent('—')
  await userEvent.click(first)
  const detail = screen.getByText('Margin').closest('.bt-detail-block') as HTMLElement
  expect(detail).toHaveTextContent('SPAN₹41,235')
  expect(detail).toHaveTextContent('Exposure₹74,560')
  expect(detail).toHaveTextContent('Cash to enter (hedge first)₹1,18,200')
  expect(detail).toHaveTextContent('Extra on expiry day₹37,280')
  expect(detail).toHaveTextContent('Peak while open₹1,55,173')
})
