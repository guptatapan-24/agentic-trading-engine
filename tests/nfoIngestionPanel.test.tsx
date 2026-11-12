import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, test, vi} from 'vitest'
import type {NfoIngestionStatus} from '../src/api/types'
import {formatNumber} from '../src/components/ui'
import {NfoIngestionPanel} from '../src/features/system/NfoIngestionPanel'

const ok: NfoIngestionStatus = {
  configured: true, available: true, state: 'UP_TO_DATE', message: 'Session 2026-11-04 is ingested and verified.',
  expected_session: '2026-11-04', latest_session: '2026-11-04', latest_completed_at: '2026-11-04T17:05:00Z',
  latest_rows: 812345, latest_source: 'x.zip', failure: null, checked_at: '2026-11-05T02:00:00Z',
  recent: [{session: '2026-11-04', state: 'COMPLETE', rows: 812345, completed_at: '2026-11-04T17:05:00Z', updated_at: null, error_category: null}],
}

function mount(body: unknown, status = 200) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(
    status === 200 ? {ok: true, data: body, error: null, meta: {}} : {ok: false, data: null, error: {code: 'X', message: 'boom', details: {}}, meta: {}},
  ), {status, headers: {'Content-Type': 'application/json'}})))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  return render(<QueryClientProvider client={client}><MemoryRouter><NfoIngestionPanel /></MemoryRouter></QueryClientProvider>)
}

afterEach(() => vi.unstubAllGlobals())

test('shows the ingested session, row count and state', async () => {
  mount(ok)
  expect(await screen.findByText('Up to date')).toBeInTheDocument()
  expect(screen.getByText('Session 2026-11-04 is ingested and verified.')).toBeInTheDocument()
  expect(screen.getAllByText('2026-11-04').length).toBeGreaterThan(0)
  expect(screen.getAllByText(formatNumber(812345, 0)).length).toBeGreaterThan(0)
  expect(screen.getByText('Ingested')).toBeInTheDocument()
})

test('shows what the last nightly run did', async () => {
  mount({...ok, last_run: {run_date: '2026-11-04', attempt: 2, status: 'FAILED', exit_code: 20, code: 'spot_unavailable', message: 'gateway not connected',
    sessions: [], failed: null, at: '2026-11-04T17:00:00Z'}})
  expect(await screen.findByText(/Last nightly run \(2026-11-04, attempt 2\): stopped \(spot_unavailable\)/)).toBeInTheDocument()
})

test('surfaces a failed night', async () => {
  mount({...ok, state: 'FAILED', message: 'Session 2026-11-05 failed to ingest; the last good session is 2026-11-04.',
    failure: {session: '2026-11-05', state: 'FAILED_RETRYABLE', error_category: 'TimeoutError', updated_at: null}})
  expect(await screen.findByText('Failed')).toBeInTheDocument()
  expect(screen.getByRole('alert')).toHaveTextContent('TimeoutError')
})

test('says so when the ledger cannot be read', async () => {
  mount({...ok, available: false, state: 'UNAVAILABLE', latest_session: null, recent: [], message: 'The ingestion ledger could not be read (OSError). Check the database connection.'})
  expect(await screen.findByText('Status unavailable')).toBeInTheDocument()
  expect(screen.getByRole('status')).toHaveTextContent('could not be read')
})

test('shows an error state when the backend call fails', async () => {
  mount(null, 500)
  expect(await screen.findByText('Ingestion status is unavailable')).toBeInTheDocument()
})

const behind: NfoIngestionStatus = {
  ...ok, state: 'BEHIND', expected_session: '2026-11-11', latest_session: '2026-11-06',
  message: 'Latest ingested session is 2026-11-06; 2026-11-11 was expected.',
  missing_sessions: ['2026-11-09', '2026-11-10', '2026-11-11'],
  manual: {run_active: false, window_open: true, window: '16:30-08:30 IST'},
}

test('when behind, each missing weekday has an ingest button that posts that session', async () => {
  const posts: Array<{url: string; body: unknown; key: string | null}> = []
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posts.push({url: String(input), body: JSON.parse(String(init.body)), key: new Headers(init.headers).get('Idempotency-Key')})
      return new Response(JSON.stringify({ok: true, data: {started: true, pid: 1, session: '2026-11-09', mode: 'session', dry_run: false}, error: null, meta: {}}),
        {status: 202, headers: {'Content-Type': 'application/json'}})
    }
    return new Response(JSON.stringify({ok: true, data: behind, error: null, meta: {}}), {status: 200, headers: {'Content-Type': 'application/json'}})
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  render(<QueryClientProvider client={client}><MemoryRouter><NfoIngestionPanel /></MemoryRouter></QueryClientProvider>)
  expect(await screen.findByText('Behind: 2026-11-09, 2026-11-10, 2026-11-11')).toBeInTheDocument()
  expect(screen.getByRole('button', {name: /Run catch-up now/})).toBeEnabled()
  await userEvent.click(screen.getByRole('button', {name: /Ingest 2026-11-09/}))
  expect(await screen.findByText(/Started ingesting 2026-11-09/)).toBeInTheDocument()
  expect(posts).toHaveLength(1)
  expect(posts[0].url).toContain('nfo-ingestion/run')
  expect(posts[0].body).toEqual({session: '2026-11-09'})
  expect(posts[0].key).toBeTruthy()
})

test('during market hours the run buttons are disabled with the reason, but a check is allowed', async () => {
  mount({...behind, manual: {run_active: false, window_open: false, window: '16:30-08:30 IST'}})
  expect(await screen.findByRole('button', {name: /Run catch-up now/})).toBeDisabled()
  expect(screen.getByRole('button', {name: /Ingest 2026-11-10/})).toBeDisabled()
  expect(screen.getByRole('button', {name: /Check \(dry run\)/})).toBeEnabled()
  expect(screen.getByText(/Ingestion runs 16:30-08:30 IST so it never shares the gateway with trading/)).toBeInTheDocument()
})

test('while a run is active every button is disabled', async () => {
  mount({...behind, manual: {run_active: true, window_open: true, window: '16:30-08:30 IST'}})
  expect(await screen.findByText(/An ingestion run is in progress; this panel refreshes/)).toBeInTheDocument()
  for (const name of [/Run catch-up now/, /Ingest 2026-11-09/, /Check \(dry run\)/]) {
    expect(screen.getByRole('button', {name})).toBeDisabled()
  }
})

test('shows a manual run and the skipped weekend session in the last-run line', async () => {
  mount({...behind, last_run: {run_date: '2026-11-12', attempt: null, status: 'OK', exit_code: 0, code: null, message: 'ingested 2 session(s)',
    sessions: ['2026-11-09', '2026-11-10'], failed: null, skipped: ['2026-11-08'], manual: true, dry_run: false, at: '2026-11-12T13:00:00Z'}})
  expect(await screen.findByText(/Last manual run \(2026-11-12\): completed, ingested 2026-11-09, 2026-11-10, skipped weekend session 2026-11-08/)).toBeInTheDocument()
})

test('during the day the run buttons work when no strategy is enabled, and say so', async () => {
  mount({...behind, manual: {run_active: false, window_open: false, window: '16:30-08:30 IST', daytime_allowed: true, enabled_strategies: 0}})
  expect(await screen.findByRole('button', {name: /Run catch-up now/})).toBeEnabled()
  expect(screen.getByRole('button', {name: /Ingest 2026-11-09/})).toBeEnabled()
  expect(screen.getByText(/Daytime run allowed: no strategy is enabled/)).toBeInTheDocument()
})

test('during the day an enabled strategy keeps the run buttons off, with the count', async () => {
  mount({...behind, manual: {run_active: false, window_open: false, window: '16:30-08:30 IST', daytime_allowed: false, enabled_strategies: 2}})
  expect(await screen.findByRole('button', {name: /Run catch-up now/})).toBeDisabled()
  expect(screen.getByText(/2 strategy\(ies\) are enabled — pause them to ingest now/)).toBeInTheDocument()
})
