import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, waitFor, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter, Route, Routes, useLocation} from 'react-router-dom'
import {afterEach, beforeEach, expect, test, vi} from 'vitest'
import type {Insights, Morning} from './data'
import {InsightsPage} from './InsightsPage'
import {MorningBar, MorningPopup} from './MorningInsight'

const condor = {
  id: 4, name: 'Weekly condor', type: 'Iron Condor', on: true, mode: 'paper', link: '/strategies/4', fit: 'DOES_NOT_SUIT' as const, fit_text: 'Does not suit this market',
  fit_evidence: {trades: 40, weeks: 22, win_rate: 0.4, average_return: -0.031},
  forecast: {status: 'RANGE' as const, low: -5200, middle: 310, high: 2400, chance_positive: 0.62, confidence: 'LOW' as const, currency: 'INR', source: 'REPLAY' as const,
    replay_trades: 120, real_trades: 3, lots: 1, largest_loss: 8100, differs: ['timeframe (replayed on 15m)']},
}
const fresh = {...condor, id: 5, name: 'New idea', fit: null, fit_text: 'Not tested in this kind of market', fit_evidence: null, forecast: {status: 'NOT_ENOUGH' as const, trades: 3, needed: 8}}
const content: Insights = {
  day: '2026-12-18', open_trades: 1,
  text: {headline: 'NIFTY is moving sideways.', market: 'It closed at 24,800.', week: 'A rough range.', yesterday: 'Thursday, 17 Dec: no trade was finished.'},
  market: {available: true, type: 'Range', type_code: 'RANGE', close: 24800, change_pct: 0.4, numbers: {iv_rank: 71, expected_move_one_day_pct: 0.77}},
  strategies: [condor, fresh, {...condor, id: 6, name: 'Switched off one', on: false}],
  week: {range: {status: 'RANGE', last_close: 24800, low: 24300, middle: 24850, high: 25400}, events: [{at: '2026-12-21T04:30:00Z', event: 'RBI policy', region: 'IN'}]},
  today: {range: {status: 'RANGE', last_close: 24800, low: 24610, middle: 24805, high: 24990}, text: 'Today: in about 8 of 10 similar past days, NIFTY closed between 24,610 and 24,990.'},
  ideas: [{id: 9, day: '2026-12-18', kind: 'CREATE', title: 'Consider a Put Credit Spread', why: 'It won more often.', risk: 'Start on paper.', evidence: {}, link: '/strategies/new?definition=PUT', status: 'NEW'}],
  attention: [{level: 'SERIOUS', text: "Today's Zerodha login is missing (paper account)", link: '/broker-sessions'}],
  track_record: {market: {forecasts: 4, right: 3, weeks: 4, expected_share: 0.8}, strategies: {forecasts: 0, right: 0, weeks: 0, expected_share: 0.8},
    ideas: {ideas: 6, followed: 1, dismissed: 2, scored: 4, worked: 3, waiting: 2, after_days: 28}},
  house_rules: ['Never trade the condor in RBI week'],
  learning: {unlocked: false, last_trained: null, method: 'LONG_RUN', conditions: [
    {key: 'examples', label: 'Replayed example trades', passed: true, have: 9000, need: 5000}, {key: 'weeks', label: 'Different market weeks', passed: false, have: 64, need: 100},
    {key: 'exam', label: 'Better than the simple method', passed: false, exam_weeks: 0}]},
}
const morning: Morning = {...content, available: true, is_today: true, built_at: '2026-12-18T03:00:00Z'}

function Where() { return <output aria-label="address">{useLocation().pathname + useLocation().search}</output> }

function show(element: React.ReactNode, replies: {insights?: unknown; morning?: unknown; status?: number} = {}) {
  const posts: {path: string; body: unknown; key: string | null}[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname
    if (init?.method === 'POST') posts.push({path, body: JSON.parse(String(init.body)), key: new Headers(init.headers).get('Idempotency-Key')})
    const status = replies.status ?? 200
    const data = path.endsWith('/insights') ? replies.insights ?? content : path.endsWith('/morning') ? replies.morning ?? morning : {available: false, signed_in: false, expires_at: null}
    return new Response(JSON.stringify({ok: status === 200, data: status === 200 ? data : null, error: status === 200 ? null : {code: 'X', message: 'Off'}, meta: {}}), {status})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><Where /><Routes><Route path="*" element={element} /></Routes></MemoryRouter></QueryClientProvider>)
  return posts
}

beforeEach(() => localStorage.clear())
afterEach(() => vi.unstubAllGlobals())

test('the Insights page answers first and shows honest ranges', async () => {
  show(<InsightsPage />)
  expect(await screen.findByText('NIFTY is moving sideways.')).toBeInTheDocument()
  expect(screen.getByRole('link', {name: /login is missing/})).toHaveAttribute('href', '/broker-sessions')
  expect(screen.getByRole('figure', {name: /Weekly condor.*low -₹5,200, middle \+₹310, high \+₹2,400/})).toBeInTheDocument()
  expect(screen.getByText('No amount yet: 3 of the 8 trades needed.')).toBeInTheDocument()
  expect(screen.getByText('Low confidence')).toBeInTheDocument()
  expect(screen.getByText('Expensive')).toBeInTheDocument()
  expect(screen.getByText('±0.77%')).toBeInTheDocument()
  expect(screen.getByText('3 of 4 right')).toBeInTheDocument()
  expect(screen.getByText('64 of 100')).toBeInTheDocument()
  expect(screen.getByText('3 of 4 would have worked')).toBeInTheDocument()
  expect(screen.getByText('Never trade the condor in RBI week')).toBeInTheDocument()
  expect(screen.getByText('Today: in about 8 of 10 similar past days, NIFTY closed between 24,610 and 24,990.')).toBeInTheDocument()
  expect(screen.getByRole('figure', {name: /NIFTY at today's close.*low 24,610/})).toBeInTheDocument()
  expect(screen.getByText('Internal research. Not investment advice.')).toBeInTheDocument()
  expect(screen.queryByText('Switched off one')).not.toBeInTheDocument()
})

test('an idea opens the filled-in create page and is remembered; dismissing only marks it', async () => {
  const user = userEvent.setup()
  const posts = show(<InsightsPage />)
  await user.click(await screen.findByRole('button', {name: 'Not for us'}))
  await waitFor(() => expect(posts).toHaveLength(1))
  expect(posts[0]).toMatchObject({path: '/api/v1/intelligence/predictions/ideas/9/decide', body: {status: 'DISMISSED'}})
  expect(posts[0].key).toBeTruthy()
  await user.click(screen.getByRole('button', {name: /Set it up/}))
  expect(screen.getByLabelText('address')).toHaveTextContent('/strategies/new?definition=PUT')
})

test('says so when the server has it switched off', async () => {
  show(<InsightsPage />, {status: 503})
  expect(await screen.findByText('Insights are switched off on this server')).toBeInTheDocument()
})

test('the morning pop-up opens once a day and leads to the insights', async () => {
  const user = userEvent.setup()
  show(<MorningPopup />)
  const dialog = await screen.findByRole('dialog', {name: 'NIFTY is moving sideways.'})
  expect(within(dialog).getByText('-₹5,200 to +₹2,400')).toBeInTheDocument()
  await user.click(within(dialog).getByRole('button', {name: /See all insights/}))
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(screen.getByLabelText('address')).toHaveTextContent('/intelligence/insights')
  expect(localStorage.getItem('finflock-morning-seen')).toBe('2026-12-18')
})

test('Escape and a link inside close the pop-up', async () => {
  const user = userEvent.setup()
  show(<MorningPopup />)
  await user.click(await screen.findByRole('link', {name: /login is missing/}))
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(screen.getByLabelText('address')).toHaveTextContent('/broker-sessions')
})

test.each([['an old day', {...morning, is_today: false}], ['none made yet', {available: false}]])('nothing pops up with %s', async (_, reply) => {
  show(<><MorningPopup /><MorningBar /></>, {morning: reply})
  await waitFor(() => expect(fetch).toHaveBeenCalled())
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(screen.queryByLabelText('Morning insight')).not.toBeInTheDocument()
})

test('the Dashboard bar stays closed for the day', async () => {
  const user = userEvent.setup()
  show(<MorningBar />)
  expect(await screen.findByText('1 thing needs attention')).toBeInTheDocument()
  await user.click(screen.getByRole('button', {name: 'Close morning bar'}))
  expect(screen.queryByLabelText('Morning insight')).not.toBeInTheDocument()
  expect(localStorage.getItem('finflock-morning-closed')).toBe('2026-12-18')
})
