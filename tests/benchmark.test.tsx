import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {fireEvent, render, screen} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {BenchmarkPage} from '../src/features/benchmark/BenchmarkPage'

const week = {week: '2026-W50', start: '2026-12-07', end: '2026-12-11', reference: '2026-12-04', days: 7, trading_days: 5,
  state: 'Complete', pnl: 932.2, nav_start: 500000, nav_end: 500932.2, return: 0.0018644, cagr: 0.10199770856145984,
  nifty_start: 25893.25, nifty_end: 25935.35, nifty_return: 0.0016259, nifty_cagr: 0.0884019899780335,
  excess_return: 0.0002385, cagr_difference: 0.013595718583426342, risk_free_return: 0.001, alpha: 0.0008}
const alpha = {n: 5, alpha_daily: 0.0002, alpha_annual: 0.0504, beta: 0.05, r_squared: 0.1, alpha_t: 0.4, correlation: 0.3, status: 'Insufficient data'}
const si = {start: '2026-12-04', end: '2026-12-11', days: 7, pnl: 932.2, return: 0.0018644, cagr: 0.10199770856145984, nifty_start: 25893.25,
  nifty_end: 25935.35, nifty_return: 0.0016259, nifty_cagr: 0.0884019899780335, excess_return: 0.0002385, cagr_difference: 0.0136, status: 'Insufficient data'}
const report = {instance_key: 'legacy:11', name: 'NIFTY condor', kind: 'Iron Condor', mode: 'PAPER', currency: 'INR', capital: 500000,
  as_of: '2026-12-11', data_tier: 1, status: 'OK', notes: [], week, since_inception: si, alpha_since_inception: alpha, alpha_recent: alpha}
const summary = {as_of: '2026-12-11', mode: 'PAPER', risk_free: {INR: 0.053}, thresholds: {min_days_cagr: 350, min_days_any: 90, min_returns: 60},
  benchmark: {symbol: 'NIFTY50', label: 'NIFTY 50 (price index)', closes: 6, last_date: '2026-12-11', last_close: 25935.35, source: 'KITE via ZERODHA session', fetched_at: null},
  rows: [
    {instance_key: 'legacy:11', name: 'NIFTY condor', kind: 'Iron Condor', mode: 'PAPER', currency: 'INR', source: 'LEGACY', status_text: 'FLAT', report},
    {instance_key: 'legacy:12', name: 'No capital', kind: 'Iron Condor', mode: 'PAPER', currency: 'INR', source: 'LEGACY', status_text: 'FLAT',
      report: {...report, instance_key: 'legacy:12', name: 'No capital', capital: null, status: 'Capital not configured', week: null, since_inception: null,
        notes: ['Set the strategy\'s capital in Strategy Scorecard → Admin, then Recompute.']}},
  ]}
const detail = {as_of: '2026-12-11', mode: 'PAPER', benchmark: summary.benchmark, report: {...report, weeks: [week],
  series: [{date: '2026-12-04', nav: 500000, strategy_index: 100, nifty_close: 25893.25, nifty_index: 100}],
  what_if_capital: {week: {rows: [{capital: 500000, strategy_cagr: 0.102, nifty_cagr: 0.0884, difference: 0.0136, configured: true}],
    break_even_capital: 573343, text: 'Beats NIFTY at any starting capital up to about 573,343'}, since_inception: {rows: [], break_even_capital: null, text: 'No P&L for this window'}},
  legs: {rows: [{instrument_id: 1, symbol: 'NIFTY26D1525900PE', expiry: '2026-12-15', strike: 25900, type: 'PE', quantity: 65, average: 111.2, mark: 139.85,
    mark_fresh: true, status: 'Open', unrealised: 1862.25, realised_net: -26.82}], first_fill: '2026-12-07T09:50:00+05:30', realised_net: -1177.05,
    unrealised: 2109.25, running_pnl: 932.2, marks_at: '2026-12-08T15:45:00+05:30', mark_quality: 'FRESH', marks_per_leg: true}}}

afterEach(() => vi.unstubAllGlobals())

function setup() {
  const posts: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname
    const ok = (data: unknown, status = 200) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}), {status})
    if (init?.method === 'POST') { posts.push(`${path} ${init.body}`); return ok({queued: true, task_id: 't'}, 202) }
    if (path.includes('/benchmark/summary')) return ok(summary)
    if (path.includes('/benchmark/instance/')) return ok(detail)
    return ok({})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/weekly-cagr']}><BenchmarkPage /></MemoryRouter></QueryClientProvider>)
  return posts
}

test('overview shows weekly CAGR against NIFTY, alpha, and says when capital is missing', async () => {
  setup()
  expect(await screen.findByText('NIFTY condor')).toBeInTheDocument()
  expect(screen.getAllByText('10.20%').length).toBeGreaterThan(0)                  // the sheet's one-week strategy CAGR
  expect(screen.getByText('+1.36 pp')).toBeInTheDocument()                // CAGR difference
  expect(screen.getAllByText('8.84%').length).toBeGreaterThan(0)           // NIFTY weekly CAGR
  expect(screen.getByText(/Capital not configured: Set the strategy's capital/)).toBeInTheDocument()
  expect(screen.getByText(/25,935.35 · 2026-12-11/)).toBeInTheDocument()
})

test('recompute is per strategy and the detail shows the sheet sections', async () => {
  const posts = setup()
  await screen.findByText('NIFTY condor')
  fireEvent.click(screen.getAllByText('Recompute')[0])
  await screen.findByText(/Recompute queued for legacy:11/)
  expect(posts.some((p) => p.includes('/scorecard/run') && p.includes('"instance":"legacy:11"'))).toBe(true)
  fireEvent.click(screen.getByText('NIFTY condor'))
  expect(await screen.findByText('Strategy vs NIFTY 50')).toBeInTheDocument()
  expect(screen.getByText('Since first fill')).toBeInTheDocument()
  expect(screen.getByText('Alpha and beta vs NIFTY 50 (Jensen)')).toBeInTheDocument()
  expect(screen.getByText(/up to about ₹573,343/)).toBeInTheDocument()
  expect(screen.getByText('NIFTY26D1525900PE')).toBeInTheDocument()
  expect(screen.getAllByText('₹932.2').length).toBeGreaterThan(0)                  // running P&L = realised + open legs
})
