import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {ScorecardPage} from '../src/features/scorecard/ScorecardPage'

const m = (value: number | null, unit: string, status: string, rating: string | null) => ({label: 'x', value, unit, status, rating, rule: 'rule text'})
const result = {
  instance_key: 'legacy:7', name: 'NIFTY condor', kind: 'Iron Condor', mode: 'PAPER', currency: 'INR', data_tier: 1,
  trade_source: 'attributed fills', capital: 200000, period: {first_day: '2026-11-02', last_day: '2026-11-18', calendar_days: 17, daily_returns: 12, weekly_returns: 2},
  trades: {closed: 3, open: 1}, drawdown_dates: {}, notes: [], error: null, run_id: 'SC-1', run_finished_at: '2026-11-18T16:10:00',
  data_quality: {reconciliation: {ok: true, engine_realised_net: 10, recorded_realised_net: 10, basis: 'x'}},
  measures: {cagr: m(0.12, 'fraction', 'Insufficient data', 'n/a'), absolute_return: m(0.01, 'fraction', 'OK', null),
    profit_factor: m(1.1, 'ratio', 'OK', 'Red flag'), cost_drag: m(0.1, 'fraction', 'OK', 'Healthy')},
}
const summary = {as_of: '2026-11-18', mode: 'PAPER', banners: [{level: 'AMBER', text: 'Capital not configured for 1 instance(s)'}],
  settings: {risk_free: {INR: 0.053}, min_days_cagr: 350, min_days_any: 90, min_returns: 60, min_weeks_tail: 40, min_trades: 20},
  last_run: {run_id: 'SC-1', as_of: '2026-11-18', status: 'COMPLETED', started_at: '', finished_at: '2026-11-18T16:10:00', trigger: 'scheduled', error: ''},
  rows: [{instance_key: 'legacy:7', name: 'NIFTY condor', kind: 'Iron Condor', source: 'LEGACY', mode: 'PAPER', currency: 'INR', started_at: null, status: 'FLAT', result},
    {instance_key: 'engine:iron_condor', name: 'Iron Condor', kind: 'Strategy Engine', source: 'ENGINE', mode: 'PAPER', currency: 'INR', started_at: null, status: '', result: null}]}

afterEach(() => vi.unstubAllGlobals())

test('overview greys measures without enough data, colours ratings and shows empty states', async () => {
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const path = new URL(input, 'http://localhost').pathname
    const ok = (data: unknown) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}))
    if (path.endsWith('/scorecard/summary')) return ok(summary)
    if (path.endsWith('/scorecard/today')) return ok({date: '2026-11-19', label: 'Intraday, not scored', rows: []})
    return ok({})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/scorecard']}><ScorecardPage /></MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText('NIFTY condor')).toBeInTheDocument()
  expect(screen.getByText('Capital not configured for 1 instance(s)')).toBeInTheDocument()
  const cagr = screen.getByText('12.0%').closest('td')!
  expect(cagr.className).toContain('sc-grey')
  expect(screen.getByText('1.10').closest('td')!.className).toContain('sc-red')
  expect(screen.getByText('10.0%').closest('td')!.className).toContain('sc-healthy')
  expect(screen.getByText('No trades recorded yet')).toBeInTheDocument()
  expect(screen.getByText(/INR 5.30%/)).toBeInTheDocument()
})
