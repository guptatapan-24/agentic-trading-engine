import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {act, render, screen, waitFor, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter, Route, Routes, useLocation} from 'react-router-dom'
import {afterEach, beforeEach, expect, test, vi} from 'vitest'
import type {ChatEvent} from './api'
import {Assistant} from './Assistant'
import {useAssistant} from './store'

function Where() { return <output aria-label="address">{useLocation().pathname + useLocation().search}</output> }

const positions = {id: 'F1', kind: 'positions', lookup: 'positions', title: 'Open trades', as_of: '2026-12-18T05:30:00Z', source: 'Live monitor', link: '/intelligence/live',
  data: {count: 1, trades: [{trade: 7, strategy: 'Weekly condor', instrument: 'NIFTY', mode: 'paper', currency: 'INR', days_to_expiry: 4, result_now: 1250.5,
    measured_at: '2026-12-18T05:27:00Z', pct_of_max_loss: 12.5, link: '/intelligence/episodes/7/report'}]}}
const answer = (extra: Record<string, unknown> = {}): ChatEvent => ({type: 'answer', answer: 'We hold one trade, up ₹1,250.50.', blocks: [{text: 'It used 12.5% of its largest loss.', sources: ['F1']}],
  followups: ['Why did it open?'], missing: [], open: null, go: false, ai: true, sources: [], ...extra} as ChatEvent)

interface Call {path: string; body: any} // eslint-disable-line @typescript-eslint/no-explicit-any
function show(replies: ChatEvent[][], {enabled = true, runs = [] as unknown[], page = '/dashboard'} = {}) {
  const calls: Call[] = []
  let turn = 0
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname
    if (path.endsWith('/assistant/chat/')) {
      calls.push({path, body: JSON.parse(String(init?.body))})
      const lines = (replies[turn++] ?? [{type: 'error', code: 'X', text: 'No more'}, {type: 'done'}]).map((e) => JSON.stringify(e)).join('\n') + '\n'
      return new Response(lines, {status: 200, headers: {'Content-Type': 'application/x-ndjson'}})
    }
    const data = path.includes('/backtest/') ? runs : {enabled, ai: true, forecasts: true, starters: ['What needs my attention today?']}
    return new Response(JSON.stringify({ok: true, data, error: null, meta: {}}), {status: 200})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[page]}><Where /><Routes><Route path="*" element={<Assistant />} /></Routes></MemoryRouter></QueryClientProvider>)
  return calls
}

class NoResize { observe() {} unobserve() {} disconnect() {} }
if (!('ResizeObserver' in globalThis)) Object.assign(globalThis, {ResizeObserver: NoResize})  // jsdom has none; browsers do

beforeEach(() => {
  localStorage.clear()
  useAssistant.getState().reset()
  useAssistant.setState({open: false, wide: false})
})
afterEach(() => vi.unstubAllGlobals())

test('nothing shows when the Assistant is switched off', async () => {
  show([], {enabled: false})
  await waitFor(() => expect(fetch).toHaveBeenCalled())
  expect(screen.queryByRole('button', {name: 'Open the Assistant'})).not.toBeInTheDocument()
})

test('a question shows progress, cards, the checked answer and follow-ups; nothing is saved', async () => {
  const user = userEvent.setup()
  const calls = show([[{type: 'status', text: 'Checking open trades'}, {type: 'cards', cards: [positions]}, answer(), {type: 'done'}]], {page: '/strategies/4'})
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.click(await screen.findByRole('button', {name: 'What needs my attention today?'}, {timeout: 8000}))
  expect(await screen.findByText('We hold one trade, up ₹1,250.50.')).toBeInTheDocument()
  const card = screen.getByRole('region', {name: 'Open trades'})
  expect(within(card).getByText('+₹1,250.50')).toBeInTheDocument()
  expect(within(card).getByRole('meter', {name: /12.5% of the largest possible loss/})).toBeInTheDocument()
  expect(screen.getByText('From Open trades')).toBeInTheDocument()
  expect(calls[0].body).toMatchObject({question: 'What needs my attention today?', page: '/strategies/4', context: {strategy: 4}, history: []})
  expect(localStorage.length).toBe(0)

  await user.click(screen.getByRole('button', {name: 'Why did it open?'}))
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1].body.history.map((h: {role: string}) => h.role)).toEqual(['user', 'assistant'])
  expect(calls[1].body.context).toMatchObject({trade: 7})  // "it" is the one trade the last answer showed
})

test('"open" requests go to the page and the chat stays open', async () => {
  const user = userEvent.setup()
  show([[answer({answer: 'Opening Weekly CAGR page.', blocks: [], open: {link: '/weekly-cagr', label: 'Weekly CAGR page'}, go: true}), {type: 'done'}]])
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'open the cagr page{Enter}')
  await waitFor(() => expect(screen.getByLabelText('address')).toHaveTextContent('/weekly-cagr'))
  expect(screen.getByRole('complementary', {name: 'Assistant'})).toBeInTheDocument()
})

test('a failure says so and Try again asks once more', async () => {
  const user = userEvent.setup()
  const calls = show([[{type: 'error', code: 'X', text: 'Something went wrong while answering. Please try again.'}, {type: 'done'}], [answer(), {type: 'done'}]])
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'What are we holding?{Enter}')
  expect(await screen.findByRole('alert')).toHaveTextContent('Something went wrong')
  await user.click(screen.getByRole('button', {name: /Try again/}))
  expect(await screen.findByText('We hold one trade, up ₹1,250.50.')).toBeInTheDocument()
  expect(calls.map((c) => c.body.question)).toEqual(['What are we holding?', 'What are we holding?'])
})

test('New chat forgets everything', async () => {
  const user = userEvent.setup()
  show([[answer(), {type: 'done'}]])
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'hi{Enter}')
  await screen.findByText('We hold one trade, up ₹1,250.50.')
  await user.click(screen.getByRole('button', {name: 'New chat'}))
  expect(screen.queryByText('We hold one trade, up ₹1,250.50.')).not.toBeInTheDocument()
  expect(useAssistant.getState().messages).toEqual([])
})

test('the backtest handover: open the tab, the person runs it, then "Explain this result"', async () => {
  const user = userEvent.setup()
  const prepare = {id: 'F1', kind: 'prepare', lookup: 'prepare_backtest', title: 'Backtest ready to run', as_of: '2026-12-18T05:30:00Z', source: 'Backtest tab',
    link: '/strategies/4?tab=backtest&from=2026-06-01&to=2026-12-18', data: {strategy: 'Weekly condor', strategy_id: 4, from: '2026-06-01', to: '2026-12-18',
      link: '/strategies/4?tab=backtest&from=2026-06-01&to=2026-12-18'}}
  const later = new Date(Date.now() + 60_000).toISOString()
  const calls = show([[{type: 'cards', cards: [prepare]}, answer({answer: 'Press Run on the Backtest tab.', blocks: []}), {type: 'done'}], [answer({answer: 'It lost a little.'}), {type: 'done'}]],
    {runs: [{id: 31, kind: 'MANUAL', status: 'DONE', created_at: later}]})
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'How would the condor have done since June?{Enter}')
  await user.click(await screen.findByRole('link', {name: /Open the Backtest tab/}))
  expect(screen.getByLabelText('address')).toHaveTextContent('/strategies/4?tab=backtest&from=2026-06-01&to=2026-12-18')
  await user.click(await screen.findByRole('button', {name: 'Explain this result'}, {timeout: 3000}))
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1].body).toMatchObject({question: 'Explain this backtest result', context: {run: 31, strategy: 4}})
  expect(calls.every((c) => !c.path.includes('/runs/'))).toBe(true)  // it never starts a backtest
})

test('Stop ends a slow answer at once', async () => {
  const user = userEvent.setup()
  vi.stubGlobal('fetch', vi.fn((input: string, init?: RequestInit) => {
    if (new URL(input, 'http://localhost').pathname.endsWith('/assistant/chat/')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))))
    }
    return Promise.resolve(new Response(JSON.stringify({ok: true, data: {enabled: true, ai: true, forecasts: true, starters: []}, error: null, meta: {}})))
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><Assistant /></MemoryRouter></QueryClientProvider>)
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'slow question{Enter}')
  await screen.findByRole('status')
  await act(async () => useAssistant.getState().stop())
  expect(await screen.findByText('Stopped.')).toBeInTheDocument()
  expect(useAssistant.getState().running).toBe(false)
})

// ---- phase 5: Teach, "This is wrong", taught list ------------------------------------------------------------
interface Sent {path: string; body: any; key: string | null} // eslint-disable-line @typescript-eslint/no-explicit-any
function showMore(replies: ChatEvent[][], {taught = [] as unknown[]} = {}) {
  const sent: Sent[] = []
  let turn = 0
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname.replace(/\/?$/, '/')
    const body = init?.body ? JSON.parse(String(init.body)) : null
    if (init?.method === 'POST') sent.push({path, body, key: new Headers(init.headers).get('Idempotency-Key')})
    if (path.endsWith('/assistant/chat/')) {
      const lines = (replies[turn++] ?? [{type: 'done'}]).map((e) => JSON.stringify(e)).join('\n') + '\n'
      return new Response(lines, {status: 200})
    }
    let data: unknown = {enabled: true, ai: true, forecasts: true, starters: []}
    if (path.endsWith('/teach/') && init?.method !== 'POST') data = taught
    else if (path.endsWith('/teach/')) data = {id: 3, kind: body.kind, kind_label: body.kind === 'HOUSE_RULE' ? 'House rule' : 'Idea to test', text: body.text, status: 'ACTIVE'}
    else if (path.includes('/teach/3/')) data = {id: 3, status: 'RETIRED'}
    else if (path.endsWith('/report/')) data = {id: 1, status: 'OPEN'}
    return new Response(JSON.stringify({ok: true, data, error: null, meta: {}}), {status: init?.method === 'POST' ? 201 : 200})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><Where /><Routes><Route path="*" element={<Assistant />} /></Routes></MemoryRouter></QueryClientProvider>)
  return sent
}

test('Teach shows what it understood and saves only after Confirm', async () => {
  const user = userEvent.setup()
  const understood = {text: 'we never trade the condor in RBI week', kind: 'HOUSE_RULE', kind_label: 'House rule', strategy: null, testable: true,
    kinds: [{kind: 'HOUSE_RULE', label: 'House rule'}, {kind: 'IDEA', label: 'Idea to test'}, {kind: 'FACT', label: 'Background fact'}], explain: 'Shown before activation.'}
  const sent = showMore([[answer({answer: 'I can remember this after you confirm.', blocks: [], followups: [], ai: false, teach: understood}), {type: 'done'}]])
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'Remember that we never trade the condor in RBI week{Enter}')
  const card = await screen.findByRole('region', {name: 'What I understood'})
  expect(sent.filter((s) => s.path.includes('/teach/'))).toHaveLength(0)
  await user.click(within(card).getByRole('radio', {name: 'Idea to test'}))
  await user.click(within(card).getByRole('button', {name: /Confirm/}))
  expect(await screen.findByText(/Saved as idea to test/)).toBeInTheDocument()
  const saved = sent.find((s) => s.path.endsWith('/teach/'))!
  expect(saved.body).toMatchObject({text: 'we never trade the condor in RBI week', kind: 'IDEA'})
  expect(saved.key).toBeTruthy()
})

test('"This is wrong" sends only that question and answer', async () => {
  const user = userEvent.setup()
  const sent = showMore([[answer(), {type: 'done'}]])
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'What are we holding?{Enter}')
  await user.click(await screen.findByRole('button', {name: /This is wrong/}))
  await user.type(screen.getByRole('textbox', {name: /What is wrong/}), 'We hold two')
  await user.click(screen.getByRole('button', {name: 'Send report'}))
  expect(await screen.findByText(/saved so we can fix the cause/)).toBeInTheDocument()
  const report = sent.find((s) => s.path.endsWith('/report/'))!
  expect(report.body).toMatchObject({question: 'What are we holding?', note: 'We hold two', answer: {answer: 'We hold one trade, up ₹1,250.50.'}})
  expect(report.body.history).toBeUndefined()
})

test('the taught list shows who taught what and can retire it', async () => {
  const user = userEvent.setup()
  const sent = showMore([], {taught: [{id: 3, kind: 'HOUSE_RULE', kind_label: 'House rule', text: 'Never trade in RBI week', strategy_key: '', author: 'asha',
    status: 'ACTIVE', created_at: '2026-12-18T04:00:00Z', retired_reason: ''}]})
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.click(await screen.findByRole('button', {name: 'What I was taught'}))
  expect(await screen.findByText('Never trade in RBI week')).toBeInTheDocument()
  expect(screen.getByText(/asha/)).toBeInTheDocument()
  await user.click(screen.getByRole('button', {name: 'Retire: Never trade in RBI week'}))
  await waitFor(() => expect(sent.some((s) => s.path.includes('/teach/3/') && s.body.retire === true)).toBe(true))
})

test('a second click while an answer is coming does not ask again', async () => {
  let release: () => void = () => {}
  const gate = new Promise<void>((resolve) => { release = resolve })
  const asked: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname
    if (path.includes('/assistant/chat')) {
      asked.push(JSON.parse(String(init?.body)).question)
      await gate
      return new Response([answer(), {type: 'done'}].map((e) => JSON.stringify(e)).join('\n') + '\n', {status: 200})
    }
    const data = path.includes('/backtest') ? [] : {enabled: true, ai: true, forecasts: true, starters: []}
    return new Response(JSON.stringify({ok: true, data, error: null, meta: {}}), {status: 200})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><Routes><Route path="*" element={<Assistant />} /></Routes></MemoryRouter></QueryClientProvider>)
  act(() => { useAssistant.getState().send('Explain the alert on trade 7', {trade: 7}) })
  act(() => { useAssistant.getState().send('Explain the alert on trade 7', {trade: 7}) })
  await waitFor(() => expect(asked).toHaveLength(1))
  release()
  expect(await screen.findByText('We hold one trade, up ₹1,250.50.', {}, {timeout: 8000})).toBeInTheDocument()
  expect(asked).toHaveLength(1)
  expect(useAssistant.getState().messages.filter((m) => m.role === 'user')).toHaveLength(1)
})

test('a trade in numbers: legs, totals, expiry table, titled sections and suggestions to test', async () => {
  const user = userEvent.setup()
  const card = {id: 'F1', kind: 'breakdown', lookup: 'trade_breakdown', title: 'test: the trade in numbers', as_of: '2026-12-21T10:31:00Z',
    source: 'Trade record and live monitor', link: '/intelligence/episodes/41/report', data: {
      status: 'open', currency: 'INR', prices: 'stale', prices_as_of: '2026-12-21T10:31:00Z', index_now: 25562, index_zone: 'below the lowest strike (25700)',
      legs: [{leg: '25700 put', action: 'Bought', entry_price: 119, price_now: 161.85, result: 2785.25},
             {leg: '25800 call', action: 'Sold', entry_price: 212.2, price_now: 15.5, result: 12785.5}],
      legs_total: 78, charges: 81.52, result_after_charges: -3.52,
      structure: {credit_received: 5941, most_it_can_make: 5941, most_it_can_lose: 559, break_even_levels: [25708.6, 25891.4], strikes: [25700, 25800, 25900]},
      expiry_table: [{index_at_expiry: 25562, result_before_charges: -559, is_index_now: true}, {index_at_expiry: 25800, result_before_charges: 5941, is_index_now: false}]}}
  show([[{type: 'cards', cards: [card]}, answer({answer: 'It is about break-even after charges, and NIFTY sits in its worst zone.',
    blocks: [{title: 'Why it is not making money', text: 'NIFTY at 25,562 is below the 25,700 bought put.', sources: ['F1']}],
    suggestions: [{text: 'Consider testing wider wings in a backtest.', sources: ['F1']}]}), {type: 'done'}]])
  await user.click(await screen.findByRole('button', {name: 'Open the Assistant'}))
  await user.type(await screen.findByRole('textbox', {name: 'Your question'}), 'Why is test not making money?{Enter}')
  const region = await screen.findByRole('region', {name: 'test: the trade in numbers'})
  expect(within(region).getByText('25700 put')).toBeInTheDocument()
  expect(within(region).getByText('+₹2,785.25')).toBeInTheDocument()
  expect(within(region).getByText('-₹3.52')).toBeInTheDocument()
  expect(within(region).getByText('25,708.6 and 25,891.4')).toBeInTheDocument()
  expect(within(region).getByText('25,562 (now)')).toBeInTheDocument()
  expect(within(region).getByText(/Prices not live/)).toBeInTheDocument()
  expect(screen.getByRole('heading', {name: 'Why it is not making money'})).toBeInTheDocument()
  const ideas = screen.getByRole('region', {name: 'Worth considering'})
  expect(within(ideas).getByText('Consider testing wider wings in a backtest.')).toBeInTheDocument()
})
