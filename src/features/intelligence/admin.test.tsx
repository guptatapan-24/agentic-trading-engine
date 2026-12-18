import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import {AdminPage} from './AdminPage'
import type {AdminMonitor} from './admin'

const row = {requests: 3, failures: 1, cost_usd: '1.25', tokens_in: 1, tokens_out: 1, tokens_thinking: 1}
const monitor: AdminMonitor = {
  generated_at: '2026-12-17T04:51:00Z', enabled: true,
  ai: {provider: 'qch', connection: 'CLOSED', models: {review: 'm', deep: 'm', fast: 'm'},
    usage: {days: 14, requests: 3, cost_usd: '1.25', requests_without_cost: 2, by_status: {OK: 2, ERROR: 1},
      by_day: [{...row, day: '2026-12-17'}], by_model: [{...row, model: 'model-a', provider: 'qch'}], by_purpose: [{...row, purpose: 'CHAT'}]}},
  operations: {reviews_pending: 4, open_episodes: 1, last_model_review_at: null, budget: {daily_usd: '2', spent_today_usd: '0.5', alarm: false, exhausted: false}},
  trade_data: {checked: 10, clean: 8, with_serious_problem: 1, problems: [{code: 'NET_MISMATCH', severity: 'SERIOUS', meaning: 'Net result is not gross result minus charges', count: 1, episode_ids: [7]}]},
  knowledge: {enabled: true, shelves: {SYSTEM: {ACTIVE: 41, ARCHIVED: 0}, LESSON: {ACTIVE: 2, ARCHIVED: 1}}, newest_market_day: '2026-12-17', market_days: 319,
    last_run: {started_at: '2026-12-17T20:31:00Z', finished_at: '2026-12-17T20:32:00Z', status: 'PARTIAL', steps: {market_days: {error: 'TimeoutError'}}, archived: 1,
      findings: [{type: 'OVERLAP', text: 'Both describe a weak entry score', keys: ['lesson-1', 'lesson-2'], by_ai: true}]},
    archived: [{id: 12, title: 'Old lesson', shelf: 'LESSON', reason: 'The lesson was refuted or retired', archived_at: '2026-12-17T20:31:00Z'}]},
  predictions: {enabled: true, ideas: {NEW: 1, FOLLOWED: 2}, morning: {enabled: true, day: '2026-12-18', built_at: '2026-12-18T03:00:00Z', ai_sentences: 4},
    learning: {unlocked: false, conditions: [{key: 'weeks', label: 'Weeks', passed: false, have: 64, need: 100}], last_trained: null, method: 'LONG_RUN',
      track_record: {forecasts: 0, right: 0, weeks: 0, expected_share: 0.8}, market_record: {forecasts: 5, right: 4, weeks: 5, expected_share: 0.8},
      exams: {SIMILARITY: {passed: false, trained_to: '2026-12-17', weeks: 30, relative: -0.02, right_share: null}, WIN_CHANCE: null, VOLATILITY: null},
      replays: {setups: 92, trades: 9000, from: '2025-09-03', to: '2026-12-17'}},
    idea_scoreboard: {ideas: 6, scored: 4, worked: 3, waiting: 2, after_days: 28},
    assistant: {enabled: true, taught: 3, reports_open: 1, reports: [{id: 1, question: 'What are we holding?', answer: 'Nothing.', note: 'We hold two', page: '/dashboard', at: '2026-12-18T05:00:00Z', status: 'OPEN'}]}},
  data: {options: {state: 'OK', latest_session: '2026-12-16', missing_sessions: ['2026-12-17']}, sources: [{name: 'rbi', state: 'FAILING', last_success: null, items_total: 12}]},
  stored_rows: {},
}

function setup({available = true} = {}) {
  let signedIn = false
  const calls: string[] = []
  const restored: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname
    calls.push(path)
    const reply = (data: unknown, status = 200, error: unknown = null) => new Response(JSON.stringify({ok: !error, data, error, meta: {}}), {status})
    if (path.endsWith('/sign-in')) {
      if (JSON.parse(String(init?.body)).password !== 'right') return reply(null, 403, {code: 'ADMIN_SIGN_IN_FAILED', message: 'The admin name or password is wrong'})
      signedIn = true
    }
    if (path.endsWith('/sign-out')) signedIn = false
    if (path.includes('/restore')) {
      restored.push(new Headers(init?.headers).get('Idempotency-Key') ?? '')
      return reply({id: 12, status: 'ACTIVE'})
    }
    if (path.endsWith('/monitor')) return reply(restored.length ? {...monitor, knowledge: {...monitor.knowledge, archived: []}} : monitor)
    return reply({available, signed_in: signedIn, expires_at: null})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><AdminPage /></MemoryRouter></QueryClientProvider>)
  return calls
}

afterEach(() => vi.unstubAllGlobals())

test('signs in from the top of the page, shows monitoring, and signs out', async () => {
  const user = userEvent.setup()
  const calls = setup()
  expect(await screen.findByText('Admin sign-in needed')).toBeInTheDocument()
  expect(calls.some((path) => path.endsWith('/monitor'))).toBe(false)

  await user.click(screen.getByRole('button', {name: 'Sign in as admin'}))
  await user.type(screen.getByLabelText('Admin name'), 'admin')
  await user.type(screen.getByLabelText('Admin password'), 'wrong')
  await user.click(screen.getByRole('button', {name: 'Sign in'}))
  expect(await screen.findByRole('alert')).toHaveTextContent('The admin name or password is wrong')

  await user.clear(screen.getByLabelText('Admin password'))
  await user.type(screen.getByLabelText('Admin password'), 'right')
  await user.click(screen.getByRole('button', {name: 'Sign in'}))
  expect(await screen.findByText('8 of 10')).toBeInTheDocument()
  expect(screen.getByText('Assistant answers')).toBeInTheDocument()
  expect(screen.getByText(/2 requests came back without a price/)).toBeInTheDocument()
  expect(screen.getByText('Net result is not gross result minus charges')).toBeInTheDocument()
  expect(screen.getByRole('tab', {name: 'Monitoring'})).toBeInTheDocument()

  expect(screen.getByText('4 of 5')).toBeInTheDocument()
  expect(screen.getByText('2 of 3')).toBeInTheDocument()
  expect(screen.getByText('-2.0%')).toBeInTheDocument()
  expect(screen.getByText('Missing: 2026-12-17')).toBeInTheDocument()
  expect(screen.getByText('Failing')).toBeInTheDocument()
  expect(screen.getByText('Failed: Market days')).toBeInTheDocument()
  expect(screen.getByText('Both describe a weak entry score')).toBeInTheDocument()
  expect(screen.getByText('3 of 4')).toBeInTheDocument()
  expect(screen.getByText('We hold two')).toBeInTheDocument()
  expect(screen.getByText('What are we holding?')).toBeInTheDocument()
  await user.click(screen.getByRole('button', {name: 'Bring back Old lesson'}))
  expect(await screen.findByText('Nothing is archived')).toBeInTheDocument()
  expect(calls.some((path) => path.includes('/admin/knowledge/12/restore'))).toBe(true)

  await user.click(screen.getByRole('button', {name: 'Sign out of admin'}))
  expect(await screen.findByText('Admin sign-in needed')).toBeInTheDocument()
  expect(screen.queryByText('8 of 10')).not.toBeInTheDocument()
})

test('hides the button when the server has no admin password', async () => {
  setup({available: false})
  expect(await screen.findByText('Admin sign-in is not set up on this server.')).toBeInTheDocument()
  expect(screen.queryByRole('button', {name: 'Sign in as admin'})).not.toBeInTheDocument()
})
