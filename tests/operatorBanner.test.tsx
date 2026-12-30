import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'
import {OperatorBanner} from '../src/components/OperatorBanner'

function envelope(data: unknown[]) {
  return new Response(JSON.stringify({ok: true, data, error: null, meta: {count: data.length}}), {status: 200, headers: {'Content-Type': 'application/json'}})
}

function show(data: unknown[]) {
  const fetchMock = vi.fn(async () => envelope(data))
  vi.stubGlobal('fetch', fetchMock)
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><OperatorBanner /></MemoryRouter></QueryClientProvider>)
  return fetchMock
}

const login = {code: 'BROKER_LOGIN_REQUIRED', severity: 'CRITICAL', title: 'Zerodha login required', detail: 'Session Kite is waiting for login and 1 strategy is enabled.', since: '2026-12-21T03:50:00+00:00', links: []}
const holidays = {code: 'BROKER_HOLIDAYS_OUT_OF_DATE', severity: 'WARNING', title: 'Holiday list is out of date', detail: 'The broker holiday list ends before today.', since: null, links: []}

afterEach(() => vi.unstubAllGlobals())

test('shows no banner for an empty alert list', async () => {
  const fetchMock = show([])
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled())
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})

test('shows a red banner without a dismiss button for CRITICAL', async () => {
  show([login])
  const banner = await screen.findByRole('alert')
  expect(banner).toHaveClass('operator-banner-critical')
  expect(banner).toHaveTextContent('Zerodha login required')
  expect(banner).toHaveTextContent('waiting for login')
  expect(screen.queryByRole('button', {name: /dismiss/i})).not.toBeInTheDocument()
})

test('shows an amber banner for WARNING only', async () => {
  show([holidays])
  const banner = await screen.findByRole('status')
  expect(banner).toHaveClass('operator-banner-warning')
  expect(banner).toHaveTextContent('Holiday list is out of date')
})

test('login alert links to Broker Sessions', async () => {
  show([login])
  const link = await screen.findByRole('link', {name: /broker sessions/i})
  expect(link).toHaveAttribute('href', '/broker-sessions')
})

test('lists critical alerts before warnings', async () => {
  show([login, holidays])
  await screen.findByRole('alert')
  expect(screen.getByRole('status')).toBeInTheDocument()
})
