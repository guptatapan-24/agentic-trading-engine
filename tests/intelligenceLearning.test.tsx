import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {LearningPage, describeEvent, describePredicate} from '../src/features/intelligence/LearningPage'

const lesson = {
  id: 4, strategy_key: 'SMA_CROSSOVER', statement: 'Very oversold entries lose', status: 'HYPOTHESIS',
  predicate: {all: [{metric: 'entry.rsi', op: '<', value: 25}, {metric: 'regime.vol_pctile', op: '>', value: 80}]},
  expected_effect: {outcome_metric: 'outcome.net_return_bps', direction: 'negative'}, supporting_trades: 3, contradicting_trades: 1,
  n: 4, forward_trades: 0, posterior_mean: 0.67, effect_size_bps: -120.5, effect_ci_low: -300, effect_ci_high: 40,
  last_matched_at: null, created_at: '2026-10-01T10:00:00Z',
  evidence: [{episode_id: 1, verdict: 'SUPPORTS', outcome_value: -50, weight: 0, forward: false, origin: true},
             {episode_id: 2, verdict: 'SUPPORTS', outcome_value: -80, weight: 0.5, forward: false, origin: false}],
  note: 'The trade that proposed this lesson is shown with weight 0: it never counts as evidence for it.',
}

function mockApi() {
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const path = new URL(input, 'http://localhost').pathname
    const ok = (data: unknown) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}))
    if (/lessons\/\d+$/.test(path)) return ok(lesson)
    if (path.endsWith('/lessons')) return ok([lesson])
    if (path.endsWith('/learning-feed')) return ok([
      {id: 1, type: 'LESSON_CREATED', episode_id: 1, lesson_id: 4, payload: {statement: 'Very oversold entries lose'}, created_at: '2026-10-01T10:00:00Z'},
      {id: 2, type: 'LESSON_REINFORCED', episode_id: 2, lesson_id: 4, payload: {statement: 'Very oversold entries lose', n: 1, status: 'HYPOTHESIS'}, created_at: '2026-10-02T10:00:00Z'}])
    if (path.endsWith('/performance')) return ok([
      {strategy_key: 'SMA_CROSSOVER', strategy_version: null, instrument: '', regime: '', structure: '', mode: '', currency: 'USD', n: 8, wins: 7, mean_return_bps: 93.75, ci_low_bps: 40, ci_high_bps: 130, sum_net_pnl: '75.5'},
      {strategy_key: 'DONCHIAN', strategy_version: null, instrument: '', regime: '', structure: '', mode: '', currency: 'INR', n: 1, wins: 0, mean_return_bps: -20, ci_low_bps: null, ci_high_bps: null, sum_net_pnl: '-2'}])
    if (path.endsWith('/calibration')) return ok([{metric: 'POP', strategy_key: '', bin: 'ALL', n: 20, predicted_mean: 0.7, observed_rate: 0.4, brier: 0.29}])
    if (path.endsWith('/digest')) return ok({window_days: 7, closed_trades: {total: 2, per_currency: {USD: {n: 2, wins: 1, net_pnl: 5}}}, lessons: {created: [], promoted: [], retired_or_refuted: [], reinforced: 0, contradicted: 0, by_status: {HYPOTHESIS: 1}}, open_suggestions: 1, notes: ['Fewer than 8 trades closed in this window: results are noise, not evidence.']})
    return ok([])
  }))
}

function renderPage() {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  return render(<QueryClientProvider client={client}><MemoryRouter><LearningPage /></MemoryRouter></QueryClientProvider>)
}

afterEach(() => vi.unstubAllGlobals())

test('describes predicates and events in plain language', () => {
  expect(describePredicate(lesson.predicate as never)).toBe('entry.rsi < 25 AND regime.vol_pctile > 80')
  expect(describeEvent({id: 1, type: 'LESSON_PROMOTED', episode_id: null, lesson_id: 1, created_at: '', payload: {statement: 'S', to: 'SUPPORTED', n: 9, posterior: 0.9}})).toContain('Promoted to SUPPORTED')
})

test('feed and digest are honest about small samples', async () => {
  mockApi()
  renderPage()
  expect(await screen.findByText(/results are noise, not evidence/)).toBeInTheDocument()
  expect(await screen.findByText(/New hypothesis to test: Very oversold entries lose/)).toBeInTheDocument()
  expect(screen.getByText(/A trade supported: Very oversold entries lose \(n = 1, now HYPOTHESIS\)/)).toBeInTheDocument()
})

test('lessons show status, n and the interval, and the drawer says the origin trade does not count', async () => {
  mockApi()
  const user = userEvent.setup()
  renderPage()
  await user.click(await screen.findByRole('tab', {name: 'Lessons'}))
  expect(await screen.findByText('n = 4 (3 for, 1 against)')).toBeInTheDocument()
  expect(screen.getByText('HYPOTHESIS', {selector: '.status-badge'})).toBeInTheDocument()
  expect(screen.getByText(/-120\.5 \(-300(\.0)? to 40(\.0)?\)/)).toBeInTheDocument()
  await user.click(screen.getByText('Very oversold entries lose'))
  const dialog = await screen.findByRole('dialog')
  expect(await within(dialog).findByText(/never counts as evidence/)).toBeInTheDocument()
  expect(within(dialog).getByText('#1 (proposed it)')).toBeInTheDocument()
  expect(within(dialog).getByText('does not count')).toBeInTheDocument()
})

test('performance keeps currencies apart and shows no interval for one trade; calibration warns about small bins', async () => {
  mockApi()
  const user = userEvent.setup()
  renderPage()
  await user.click(await screen.findByRole('tab', {name: 'Performance'}))
  expect(await screen.findByText('8 (7 winning)')).toBeInTheDocument()
  expect(screen.getByText('no interval (n < 2)')).toBeInTheDocument()
  expect(screen.getByText('75.5 USD')).toBeInTheDocument()
  expect(screen.getByText('-2 INR')).toBeInTheDocument()
  await user.click(screen.getByRole('tab', {name: 'Calibration'}))
  expect(await screen.findByText('All (Brier score)')).toBeInTheDocument()
  expect(screen.getByText(/never raise an alarm/)).toBeInTheDocument()
})
