// Weekly CAGR page: the benchmark notebook's blocks (risk, NIFTY TRI, passive indices, peers refreshed daily, the
// risk / return chart, downloads, Admin). Values below are the shapes the backend serves (Backend docs section 8).
import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {fireEvent, render, screen, within} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {BenchmarkPage} from '../src/features/benchmark/BenchmarkPage'
import {flatten, toCsv} from '../src/features/benchmark/format'

const week = {week: '2026-W50', start: '2026-12-07', end: '2026-12-11', reference: '2026-12-04', days: 7, trading_days: 5,
  state: 'Complete', window: 'Week', pnl: 932.2, nav_start: 100000, nav_end: 100932.2, return: 0.009322, cagr: 0.62,
  nifty_start: 25893.25, nifty_end: 25935.35, nifty_return: 0.0016259, nifty_cagr: 0.0884, excess_return: 0.0077,
  cagr_difference: 0.53, risk_free_return: 0.001, alpha: 0.0083, alpha_status: 'Insufficient data'}
const si = {start: '2026-12-11', end: '2026-12-16', days: 5, pnl: 2055.22, return: 0.0205522, cagr: 3.4154, nifty_start: 25921.8,
  nifty_end: 25666.7, nifty_return: -0.00984, nifty_cagr: -0.5136, excess_return: 0.0304, cagr_difference: 3.929, status: 'Insufficient data',
  indicative_only: true, nifty_tri_start: 39408.1, nifty_tri_end: 39032.39, nifty_tri_return: -0.009534, nifty_tri_cagr: -0.5043, cagr_difference_tri: 3.9197}
const m = (value: number | null, status = 'Insufficient data', rating: string | null = 'n/a') => ({value, status, rating})
const risk = {cagr: m(3.4154), absolute_return: m(0.0206, 'OK', null), calmar: m(12.3), max_drawdown: m(-0.0021), longest_underwater: m(1),
  sharpe: m(9.1), sortino: m(20.2), volatility: m(0.04), cvar_95_weekly: m(-0.003),
  capture: {weeks: 0, up_weeks: 0, down_weeks: 0, up_capture: null, down_capture: null, win_weeks: null, status: 'Insufficient data'}}
const vsIndex = {index_key: 'iron_condor', index_label: 'NIFTY Weekly Iron Condor (passive)', note: null, index_start: '2026-12-11',
  index_end: '2026-12-16', index_return: 0.0123, index_cagr: 1.44, index_max_drawdown: -0.004, excess_cagr: 1.97, alpha_annual: 0.9,
  beta: 0.3, r_squared: 0.2, n: 3, alpha_status: 'Insufficient data', cagr_status: 'Insufficient data', indicative_only: true}
const vsPeers = {
  thetarules: {peer_id: 'thetarules_iron_condor', name: 'ThetaRules NIFTY Iron Condor', cagr: 0.108, max_dd: -0.144, calmar: 0.75, stale: false,
    cagr_gap: 3.3074, calmar_gap: 11.55, ytd: 0.104, ytd_gap: -0.0834, ours_ytd: 0.0206, ours_ytd_partial: true},
  quantsapp: {count: 3, basis: 'after costs', median_per_lot_year: 12836, best_per_lot_year: 18150, best_name: 'Quantsapp: Max-pain condor',
    ours_per_lot_year: null, ours_lots_per_position: null, gap: null, stale: false},
  crisil_cat3: {peer_id: 'crisil_aif_cat3', cagr: 0.127, gap: 3.2884, stale: false}, live_peers: null,
  published_backtests: {count: 1, percentile: 1}, ours: {ytd: 0.0206, ytd_partial: true, pnl_per_year: 150031, lots: null},
  cagr_status: 'Insufficient data', indicative_only: true}
const alpha = {n: 3, alpha_daily: 0.001, alpha_annual: 0.252, beta: 0.05, r_squared: 0.1, alpha_t: 0.4, correlation: 0.3, status: 'Insufficient data'}
const report = {instance_key: 'legacy:22', name: 'test', kind: 'Iron Condor', mode: 'PAPER', currency: 'INR', capital: 100000, as_of: '2026-12-16',
  data_tier: 1, status: 'OK', notes: [], week, since_inception: si, alpha_since_inception: alpha, alpha_recent: alpha,
  structure: 'iron_condor', underlying: 'NIFTY', risk, vs_index: vsIndex, vs_peers: vsPeers}
const idx = (key: string, label: string, cagr: number) => ({key, label, rule: {short_otm_pct: 0.02, wing_pts: 150}, capital: 100000, positions: 67,
  start: '2025-09-01', end: '2026-12-16', days: 471, cagr, max_drawdown: -0.4, calmar: null, sharpe: -0.8, status: 'OK', indicative_only: false})
const peer = (o: Record<string, unknown>) => ({peer_id: 'x', enabled: true, provider: 'ThetaRules', name: 'x', kind: 'published NIFTY strategy backtest',
  structure: 'iron_condor', underlying: 'NIFTY', data_kind: 'backtest', verification: 'third_party_backtest', source: '', source_url: 'https://thetarules.com/in/',
  as_of: '2026-12-17', checked_on: '2026-12-17', review_days: 30, period_start: '2020-01-01', period_end: '2026-12-17', cagr: null, max_dd: null,
  sharpe: null, calmar: null, alpha_annual: null, beta: null, pnl_inr: null, pnl_inr_after_costs: null, max_dd_inr: null, trades: null, win_rate: null,
  profit_factor: null, lots: null, ytd_return: null, ytd_year: null, worst_year: null, holding: null, expiry_cycle: null, capital_basis: '',
  net_of_costs: '', notes: '', updated_by: 'refresh', updated_at: '', fetch: 'scrape', fetch_url: '', yearly_returns: null, last_changed: null,
  scrape_status: 'ok', stale: false, metrics_source: 'as reported', calmar_calc: null, pnl_inr_per_lot_year: null, pnl_basis: null, ...o})
const peers = [
  peer({peer_id: 'thetarules_iron_butterfly', name: 'ThetaRules NIFTY Iron Butterfly', structure: 'iron_butterfly', cagr: -0.044, max_dd: -0.345,
    worst_year: -0.088, ytd_return: -0.107, ytd_year: 2026, calmar_calc: -0.1275, yearly_returns: {2025: 0.01, '2026 YTD': -0.107}}),
  peer({peer_id: 'quantsapp_ic_maxpain', provider: 'Quantsapp', name: 'Quantsapp: Max-pain condor', pnl_inr: 24949, pnl_inr_after_costs: 18150,
    trades: 34, win_rate: 0.79, profit_factor: 1.9, holding: 'Positional', expiry_cycle: 'weekly', pnl_inr_per_lot_year: 18150, pnl_basis: 'after costs',
    scrape_status: 'failed: HTTP 503', stale: true}),
  peer({peer_id: 'crisil_aif_cat3', provider: 'CRISIL', name: 'CRISIL AIF Index - Cat III (INR), 10-year', structure: 'aggregate', data_kind: 'aggregate',
    verification: 'index_provider', cagr: 0.127}),
]
const summary = {as_of: '2026-12-16', mode: 'PAPER', risk_free: {INR: 0.053}, thresholds: {min_days_cagr: 350, min_days_any: 90, min_returns: 60},
  benchmark: {symbol: 'NIFTY50', label: 'NIFTY 50 (price index)', closes: 248, last_date: '2026-12-16', last_close: 25666.7, source: 'NSE ind_close_all', fetched_at: null},
  rows: [{instance_key: 'legacy:22', name: 'test', kind: 'Iron Condor', mode: 'PAPER', currency: 'INR', source: 'LEGACY', status_text: 'PAUSED', report}],
  benchmarks: {indices: [idx('iron_condor', 'NIFTY Weekly Iron Condor (passive)', -0.32), {...idx('mix', 'NIFTY Weekly Multi-Strategy (passive)', -0.14), rule: null}],
    market: [{key: 'NIFTY50', label: 'NIFTY 50 (price)', kind: 'market index', note: 'Exchange index', closes: 248, start: '2025-12-16', end: '2026-12-16',
      days: 365, cagr: 0.051, max_drawdown: -0.09, calmar: 0.57, sharpe: 0.1, status: 'OK', indicative_only: false},
    {key: 'NIFTY50_TRI', label: 'NIFTY 50 TRI', kind: 'market index', note: 'Total return', closes: 248, start: '2025-12-16', end: '2026-12-16',
      days: 365, cagr: 0.064, max_drawdown: -0.088, calmar: 0.73, sharpe: 0.2, status: 'OK', indicative_only: false}],
    chain: {first: '2025-09-01', last: '2026-12-16', days_ok: 318, days_missing: 17, days_not_yet: 0, last_fetched: '2026-12-17T03:00:00Z', source: 'NSE F&O bhavcopy (UDiFF)'},
    settings: {}, costs: 'Zerodha charges calculator'},
  peers,
  peer_refresh: {id: 4, trigger: 'scheduled', day: '2026-12-17', status: 'PARTIAL', started_at: '2026-12-17T10:40:00Z', finished_at: '2026-12-17T10:41:00Z',
    failed: ['quantsapp_ic_maxpain'], partial: [], added: ['quantsapp_regime_scored_intraday_iron_fly'], tri: {stored: 1, rejected: []}, error: ''},
  context: {sebi_fy26_individual_fo_loss_share: 0.877, note: 'SEBI FY26 study: 87.7% of individual equity-derivatives traders made net losses (90.9% in FY25).',
    source_url: 'https://www.sebi.gov.in/x.pdf'}}
const detail = {as_of: '2026-12-16', mode: 'PAPER', benchmark: summary.benchmark, report: {...report, weeks: [week], series: [], legs: null}}
const trades = [{opened: '2026-12-08', expiry: '2026-12-15', legs: [['C', 26500, -1], ['C', 26650, 1], ['P', 25400, -1], ['P', 25250, 1]], lot_size: 65,
  spot_open: 25935.35, spot_expiry: 25900.6, settle_source: 'bhavcopy underlying', credit: 1869.74, charges: 120.5, net_pnl: 1749.24, status: 'settled'}]

afterEach(() => vi.unstubAllGlobals())

function setup(path = '/weekly-cagr', data = summary) {
  const posts: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const url = new URL(input, 'http://localhost')
    const ok = (d: unknown, status = 200) => new Response(JSON.stringify({ok: true, data: d, error: null, meta: {}}), {status})
    if (init?.method === 'POST') { posts.push(`${url.pathname} ${init.body}`); return ok({queued: true}, 202) }
    if (url.pathname.includes('/benchmark/summary')) return ok(data)
    if (url.pathname.includes('/benchmark/instance/')) return ok(detail)
    if (url.pathname.includes('/benchmark/peers')) return ok({peers})
    if (url.pathname.includes('/benchmark/indices')) return ok({...summary.benchmarks, trades: url.searchParams.get('key') ? trades : undefined})
    return ok({})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}><BenchmarkPage /></MemoryRouter></QueryClientProvider>)
  return posts
}

test('the overview adds risk, passive-index and peer columns, greyed while indicative', async () => {
  setup()
  await screen.findByText('test')
  for (const h of ['Calmar', 'Max DD', 'CVaR 95% wk', 'Index CAGR', 'Excess CAGR', 'ThetaRules (same type)', 'YTD ThetaRules', '₹/lot/yr Quantsapp', 'Gap vs CRISIL Cat III'])
    expect(screen.getByText(h)).toBeInTheDocument()
  const idxCagr = screen.getByText('144.00%').closest('td')!                           // a few days of index history annualised
  expect(idxCagr.className).toContain('sc-grey')
  expect(idxCagr.querySelector('sup')).not.toBeNull()
  expect(screen.getByText('10.80%')).toBeInTheDocument()                              // ThetaRules iron condor CAGR
  expect(screen.getByText('₹12,836')).toBeInTheDocument()                             // Quantsapp median per lot and year
  expect(screen.getByText('+328.84 pp').closest('td')!.className).toContain('sc-grey')  // CRISIL gap from 5 days: indicative
  fireEvent.click(screen.getByRole('button', {name: 'vs peers'}))                       // a column group can be hidden
  expect(screen.queryByText('ThetaRules (same type)')).not.toBeInTheDocument()
})

test('an older backend without the blocks keeps the old table', async () => {
  const {risk: _r, vs_index: _i, vs_peers: _p, ...old} = report
  setup('/weekly-cagr', {...summary, rows: [{...summary.rows[0], report: old as typeof report}]})
  await screen.findByText('test')
  expect(screen.queryByText('Calmar')).not.toBeInTheDocument()
  expect(screen.queryByRole('button', {name: 'vs peers'})).not.toBeInTheDocument()
})

test('the detail shows risk, TRI, the passive index and peers of the same structure', async () => {
  setup('/weekly-cagr?instance=legacy:22')
  expect(await screen.findByText('Risk')).toBeInTheDocument()
  expect(screen.getByText('CAGR (vs risk-free)')).toBeInTheDocument()
  expect(screen.getByText('NIFTY 50 TRI return (dividends reinvested)')).toBeInTheDocument()
  expect(screen.getByText('-0.953%')).toBeInTheDocument()
  expect(screen.getByText('vs NIFTY Weekly Iron Condor (passive)')).toBeInTheDocument()
  const peersSec = screen.getByText('vs peers (Iron condor)').closest('section')!
  expect(within(peersSec).getByText(/ThetaRules: ThetaRules NIFTY Iron Condor/)).toBeInTheDocument()
  expect(within(peersSec).getByText(/Ours 2.06% \(partial year\)/)).toBeInTheDocument()
  expect(within(peersSec).getByText('Ours: lots per position unknown')).toBeInTheDocument()
  expect(within(peersSec).getByText(/not like for like with a multi-year figure/)).toBeInTheDocument()
})

test('benchmarks and peers: NIFTY rows, passive indices, peers with their freshness, refresh and positions', async () => {
  const posts = setup('/weekly-cagr?view=benchmarks')
  expect(await screen.findByText('NIFTY 50 TRI')).toBeInTheDocument()
  expect(screen.getByText('NIFTY 50 (price)')).toBeInTheDocument()
  expect(screen.getByText('-32.00%')).toBeInTheDocument()                             // passive iron condor index CAGR
  expect(screen.getByText(/Last peer refresh/).textContent).toContain('failed: quantsapp_ic_maxpain')
  expect(screen.getByText(/87.7% of individual equity-derivatives traders/)).toBeInTheDocument()
  const maxpain = screen.getByText('Quantsapp: Max-pain condor').closest('tr')!
  expect(maxpain.textContent).toContain('STALE')
  expect(maxpain.textContent).toContain('₹18,150')
  expect(screen.getByText('ThetaRules NIFTY Iron Butterfly').closest('tr')!.textContent).toContain('-8.80%')   // worst full year
  fireEvent.click(screen.getByText('Refresh peers now'))
  await screen.findByText(/Refresh queued/)
  expect(posts.some((p) => p.includes('/benchmark/peers/refresh'))).toBe(true)          // the client drops the trailing slash
  fireEvent.change(screen.getByLabelText('Passive index'), {target: {value: 'iron_condor'}})
  expect(await screen.findByText('S 26500CE; L 26650CE; S 25400PE; L 25250PE')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', {name: 'backtest'}))                       // filter by data kind
  expect(screen.queryByText('Quantsapp: Max-pain condor')).not.toBeInTheDocument()
})

test('admin saves only the fields that changed', async () => {
  const posts = setup('/weekly-cagr?view=admin')
  const select = await screen.findByLabelText('Peer')
  fireEvent.change(select, {target: {value: 'crisil_aif_cat3'}})
  fireEvent.change(screen.getByLabelText('CAGR (fraction)'), {target: {value: '0.13'}})
  fireEvent.change(screen.getByLabelText('Fetch (manual / scrape / csv_url / json_url)'), {target: {value: 'manual'}})
  fireEvent.click(screen.getByText('Save peer'))
  await screen.findByText(/Saved/)
  const sent = posts.find((p) => p.includes('/benchmark/peers {'))!
  expect(JSON.parse(sent.split(' ').slice(1).join(' '))).toEqual({peer_id: 'crisil_aif_cat3', cagr: 0.13, fetch: 'manual'})
})

test('downloads flatten nested blocks like the notebook CSV', () => {
  const flat = flatten({a: 1, vs_peers: {thetarules: {cagr: 0.108}}, notes: ['x']})
  expect(flat).toEqual({a: 1, 'vs_peers.thetarules.cagr': 0.108, notes: ['x']})
  expect(toCsv([{a: 'x,y', b: null}, {a: 'q"r', c: 2}])).toBe('a,b,c\n"x,y",,\n"q""r",,2\n')
})
