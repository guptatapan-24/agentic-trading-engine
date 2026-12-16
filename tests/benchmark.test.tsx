import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {fireEvent, render, screen} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {BenchmarkPage, dt} from '../src/features/benchmark/BenchmarkPage'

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

test('week to date is the 7-day window and since-inception under 90 days is greyed, not a headline', async () => {
  // Iron Condor 2 Test, 9 Dec 2026: Rs 897.60 on Rs 1 lakh; the first version annualised 2 days (410.80%)
  const wtd = {...week, week: '2026-W50', start: '2026-12-08', end: '2026-12-09', reference: '2026-12-02', days: 7, trading_days: 5,
    state: 'Week to date', window: 'Last 7 days', before_first_day: true, pnl: 897.6, return: 0.008976, cagr: 0.5935,
    nifty_start: null, nifty_end: null, nifty_return: null, nifty_cagr: null, excess_return: null, cagr_difference: null, alpha: null}
  const si2 = {...si, start: '2026-12-07', end: '2026-12-09', days: 2, pnl: 897.6, return: 0.008976, cagr: 4.108, status: 'Insufficient data',
    indicative_only: true, nifty_cagr: null}
  const original = summary.rows[0].report
  ;(summary.rows[0] as {report: unknown}).report = {...report, capital: 100000, week: wtd, since_inception: si2}
  setup()
  await screen.findByText('NIFTY condor')
  expect(screen.getByText(/12-02 → 12-09/)).toBeInTheDocument()
  expect(screen.getByText(/Last 7 days \(week to date\) · 7 d/)).toBeInTheDocument()
  expect(screen.getByText('59.35%').closest('td')!.className).toContain('sc-pos')
  const incep = screen.getByText('410.80%').closest('td')!
  expect(incep.className).toContain('sc-grey')
  expect(incep.getAttribute('title')).toContain('2 days annualised')
  summary.rows[0].report = original
})

test('Fetch NIFTY closes shows what the worker did: the broker\'s error, then the closes stored', async () => {
  const failed = {id: 3, trigger: 'manual', status: 'FAILED', started_at: '2026-12-09T10:00:00Z', finished_at: '2026-12-09T10:00:02Z',
    stored: 0, source: '', first_date: null, last_date: null, error: 'IBKR session: GatewayCommandFailed: No market data permissions for NSE IND'}
  const ok = {...failed, id: 4, status: 'OK', stored: 5, source: 'IBKR via IBKR session', first_date: '2026-11-10', last_date: '2026-12-08', error: ''}
  const b = summary.benchmark as Record<string, unknown>
  b.last_sync = failed
  try {
    const posts = setup()
    expect(await screen.findByText(/2026-12-09 15:30 IST · manual\) failed: IBKR session: GatewayCommandFailed: No market data permissions/)).toBeInTheDocument()
    b.last_sync = ok                                                       // the worker's next attempt succeeds
    fireEvent.click(screen.getByText('Fetch NIFTY closes'))
    expect(await screen.findByText(/15:30 IST · manual\): stored 5 closes \(2026-11-10 → 2026-12-08\) from IBKR via IBKR session/)).toBeInTheDocument()
    expect(posts.some((p) => p.includes('/benchmark/sync'))).toBe(true)
    expect(screen.queryByText(/failed:/)).not.toBeInTheDocument()
  } finally {
    delete b.last_sync
  }
})

test('times are shown in IST whatever offset the API sends', () => {
  expect(dt('2026-12-10T10:40:12.5Z')).toBe('2026-12-10 16:10')                   // server timestamp (UTC)
  expect(dt('2026-12-10T10:40:00+00:00')).toBe('2026-12-10 16:10')
  expect(dt('2026-12-07T09:50:00+05:30')).toBe('2026-12-07 09:50')                // marks already in IST
  expect(dt('2026-12-07T09:50:00')).toBe('2026-12-07 09:50')                      // no offset: as is
  expect(dt(null)).toBe('—')
})

test('an OK fetch without today\'s close says so', async () => {
  const b = summary.benchmark as Record<string, unknown>
  b.last_sync = {id: 9, trigger: 'end-of-day', status: 'OK', started_at: '2026-12-10T10:30:00Z', finished_at: '2026-12-10T10:30:04Z',
    stored: 21, source: 'KITE via ZERODHA session', first_date: '2026-11-09', last_date: '2026-12-09',
    error: 'Today\'s close (2026-12-10) is not available yet: ZERODHA session: no close for 2026-12-10 yet.'}
  try {
    setup()
    expect(await screen.findByText(/2026-12-10 16:00 IST · end-of-day\): stored 21 closes .* Today's close \(2026-12-10\) is not available yet/)).toBeInTheDocument()
  } finally {
    delete b.last_sync
  }
})

test('the table adds up: Last 7 days is shown apart and the current week has a Monday-to-date row', async () => {
  const last7 = {...week, week: '2026-W51', start: '2026-12-14', end: '2026-12-16', reference: '2026-12-09', days: 7, state: 'Week to date',
    window: 'Last 7 days', pnl: 500, alpha_status: 'Insufficient data'}
  const mtd = {...week, week: '2026-W51', start: '2026-12-14', end: '2026-12-16', reference: '2026-12-11', days: 5, state: 'Week to date',
    window: 'Monday to date', pnl: 300, cagr: null, nifty_cagr: null, cagr_difference: null, alpha_status: 'Insufficient data'}
  const complete = {...week, pnl: 500, alpha_status: 'Insufficient data'}
  const original = detail.report
  ;(detail as {report: unknown}).report = {...original, weeks: [complete, last7], monday_to_date: mtd,
    data_quality: {carried_forward_days: 3, nifty_missing_days: 2}}
  setup()
  fireEvent.click(await screen.findByText('NIFTY condor'))
  await screen.findByText('Week by week')
  const table = screen.getByText('Week by week').closest('section')!.querySelector('table')!
  expect(table.querySelectorAll('tbody tr')).toHaveLength(2)                       // the rolling row is not a table row
  expect(table.textContent).toContain('Monday to date')
  expect(table.textContent).toContain('₹300')
  expect(screen.getByText(/overlaps the previous week so it is not in the table/)).toBeInTheDocument()
  expect(screen.getByText('Carried-forward days').parentElement!.textContent).toContain('3')
  expect(screen.getByText('NIFTY closes missing').parentElement!.textContent).toContain('2')
  ;(detail as {report: unknown}).report = original
})

test('weekly alpha is greyed and starred while the beta behind it has too little data', async () => {
  const weak = {...week, alpha_status: 'Insufficient data'}
  const original = summary.rows[0].report
  ;(summary.rows[0] as {report: unknown}).report = {...report, week: weak}
  setup()
  await screen.findByText('NIFTY condor')
  const cell = screen.getByText('0.08%').closest('td')!
  expect(cell.className).toContain('sc-grey')
  expect(cell.querySelector('sup')).not.toBeNull()
  expect(cell.getAttribute('title')).toContain('Insufficient data')
  summary.rows[0].report = original
})
