import page from '../src/features/system/SystemPage.tsx?raw'
import {render, screen, waitFor, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {MemoryRouter} from 'react-router-dom'
import {queries} from '../src/api/queries'
import type {IngestionRun, IngestionStatus} from '../src/api/types'
import {IngestionCard, confirmText, disabledReason, formatDay, overallProgress} from '../src/features/system/IngestionCard'

const GREEN = {ok: true, detail: 'fine', checked_at: '2026-10-08T10:00:00Z', latency_ms: 5}

function status(overrides: Partial<IngestionStatus> = {}): IngestionStatus {
  return {
    enabled: true,
    runner: {online: true, last_heartbeat_at: '2026-10-08T10:00:00Z', runner_id: 'desk-nfo', version: '1.0.0'},
    checks: {
      netbird: {...GREEN, detail: 'NetBird connected; TCP and SELECT 1 ok'}, tws: {...GREEN, detail: 'API handshake ok'},
      dropbox: {...GREEN, detail: 'token valid; 3 file(s) listed'}, disk: {...GREEN, detail: '40.0 GB free'},
    },
    latest_db_date: '2026-10-07', pending_dates: ['2026-10-08'], dropbox_newest_date: '2026-10-08',
    can_start: true, blocked_reasons: [], active_run: null, last_run: null, ...overrides,
  }
}

function run(overrides: Partial<IngestionRun> = {}): IngestionRun {
  return {
    id: 5, status: 'INGESTING', requested_by: 'operator', claimed_by: 'desk-nfo', attempt_count: 1, lease_expires_at: null,
    progress: {session_index: 2, session_total: 4, session: '2026-10-09', phase: 'UPLOAD', fraction: 0.5, rows: 10},
    summary: {}, error_code: '', message: '', late_completion: false, created_at: '2026-10-08T10:00:00Z', claimed_at: null,
    finished_at: null, updated_at: '2026-10-08T10:00:00Z', ...overrides,
  }
}

interface Route {status?: number; body?: unknown; error?: {code: string; message: string; details?: unknown}}

function mockApi(routes: Record<string, Route | (() => Route)>) {
  const calls: {url: string; init?: RequestInit}[] = []
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({url: String(url), init})
    const key = Object.keys(routes).find((candidate) => String(url).includes(candidate))
    if (!key) return new Response(JSON.stringify({ok: false, data: null, error: {code: 'NOT_FOUND', message: 'no route'}}), {status: 404})
    const route = typeof routes[key] === 'function' ? (routes[key] as () => Route)() : (routes[key] as Route)
    if (route.error) return new Response(JSON.stringify({ok: false, data: null, error: route.error, meta: {}}), {status: route.status || 400})
    return new Response(JSON.stringify({ok: true, data: route.body, error: null, meta: {}}), {status: route.status || 200})
  })
  vi.stubGlobal('fetch', fetchMock)
  return {calls, fetchMock}
}

function renderCard() {
  const client = new QueryClient({defaultOptions: {queries: {retry: false, gcTime: 0}}})
  return render(<QueryClientProvider client={client}><MemoryRouter><IngestionCard /></MemoryRouter></QueryClientProvider>)
}

afterEach(() => vi.unstubAllGlobals())

describe('pure helpers', () => {
  it('computes overall progress as (session_index - 1 + fraction) / session_total', () => {
    expect(overallProgress({session_index: 2, session_total: 4, fraction: 0.5})).toBeCloseTo(0.375)
    expect(overallProgress({session_index: 1, session_total: 1, fraction: 1})).toBe(1)
    expect(overallProgress({session_index: 0, session_total: 3, fraction: 0.4})).toBe(0)
    expect(overallProgress({session_index: 9, session_total: 3, fraction: 1})).toBe(1)
    expect(overallProgress({})).toBe(0)
    expect(overallProgress(undefined)).toBe(0)
  })

  it('formats dates without a timezone shift', () => {
    expect(formatDay('2026-10-08')).toBe('08 Oct 2026')
    expect(formatDay('2026-10-07', false)).toBe('07 Oct')
  })

  it('states what will be ingested', () => {
    expect(confirmText(status())).toBe('08 Oct 2026, 1 file; DB currently has data through 07 Oct')
    expect(confirmText(status({pending_dates: ['2026-10-08', '2026-10-09']}))).toBe('08 Oct 2026, 09 Oct 2026, 2 files; DB currently has data through 07 Oct')
    expect(confirmText(status({latest_db_date: null}))).toContain('DB has no data yet')
  })

  it('explains every way the button can be disabled, most important first', () => {
    expect(disabledReason(status())).toBeNull()
    expect(disabledReason(status({runner: {online: false, last_heartbeat_at: null, runner_id: null, version: null}}))).toMatch(/runner is offline/i)
    expect(disabledReason(status({checks: {...status().checks, tws: {...GREEN, ok: false, detail: 'nothing is listening'}}}))).toMatch(/TWS.*nothing is listening/)
    expect(disabledReason(status({checks: {...status().checks, disk: undefined}}))).toMatch(/Disk.*not been reported/i)
    expect(disabledReason(status({active_run: run()}))).toMatch(/already running/i)
    expect(disabledReason(status({pending_dates: []}))).toMatch(/nothing new/i)
    expect(disabledReason(status({can_start: false, blocked_reasons: ['Backend says no.']}))).toBe('Backend says no.')
  })
})

describe('polling', () => {
  const interval = (data: IngestionStatus | undefined, error?: unknown) => {
    const fn = queries.ingestionStatus().refetchInterval as unknown as (q: unknown) => number | false
    return fn({state: {data, error}})
  }
  it('polls every 10 s while idle and 2.5 s while a run is active', () => {
    expect(interval(status())).toBe(10_000)
    expect(interval(status({active_run: run()}))).toBe(2_500)
  })
  it('stops polling when signed out or when the feature is off, but survives a network error', () => {
    expect(interval(undefined, {status: 503})).toBe(false)
    expect(interval(undefined, {status: 401})).toBe(false)
    expect(interval(undefined, {status: 403})).toBe(false)
    expect(interval(status(), {status: 0})).toBe(10_000)
  })
  it('polls the run detail only while that run is active', () => {
    expect(queries.ingestionRun(5, true).refetchInterval).toBe(2_500)
    expect(queries.ingestionRun(5, false).refetchInterval).toBe(false)
  })
})

describe('System page wiring', () => {
  it('always renders the card (the backend decides who may use it) and keeps it out of the page refresh', () => {
    expect(page).toMatch(/^\s*<IngestionCard \/>\s*$/m)
    expect(page).not.toMatch(/is_admin && <IngestionCard/)
    const refresh = page.split('\n').find((line) => line.includes('const refresh')) || ''
    expect(refresh).not.toMatch(/ingestion/)
  })
})

describe('IngestionCard', () => {
  it('shows runner and every check with detail, dates, and an enabled button', async () => {
    mockApi({'ingestion/status': {body: status()}, 'ingestion/runs': {body: {run: run()}}})
    renderCard()
    expect(await screen.findByRole('button', {name: 'Ingest latest data'})).toBeEnabled()
    const list = screen.getByRole('list', {name: 'Ingestion checks'})
    for (const text of ['Runner', 'NetBird', 'TWS', 'Dropbox', 'Disk', 'NetBird connected; TCP and SELECT 1 ok', 'API handshake ok', '40.0 GB free']) {
      expect(within(list).getByText(text)).toBeInTheDocument()
    }
    expect(within(list).getAllByText('OK')).toHaveLength(5)
    expect(screen.getByText('07 Oct 2026')).toBeInTheDocument()
    expect(screen.getAllByText('08 Oct 2026').length).toBeGreaterThanOrEqual(2)
    expect(screen.queryByRole('note')).not.toBeInTheDocument()
  })

  it('shows red checks as FAILED with their detail and a visible reason on the disabled button', async () => {
    const red = status({checks: {...status().checks, tws: {...GREEN, ok: false, detail: 'nothing is listening on 127.0.0.1:7497'}}, can_start: false, blocked_reasons: ['TWS is not ready']})
    mockApi({'ingestion/status': {body: red}})
    renderCard()
    expect(await screen.findByRole('button', {name: 'Ingest latest data'})).toBeDisabled()
    expect(screen.getByText('nothing is listening on 127.0.0.1:7497')).toBeInTheDocument()
    expect(within(screen.getByRole('list', {name: 'Ingestion checks'})).getByText('FAILED')).toBeInTheDocument()
    expect(screen.getByRole('note')).toHaveTextContent(/TWS.*nothing is listening/)
  })

  it.each([
    ['runner offline', {runner: {online: false, last_heartbeat_at: null, runner_id: null, version: null}}, /runner is offline/i],
    ['nothing new', {pending_dates: []}, /nothing new/i],
    ['a run active', {active_run: run()}, /already running/i],
  ])('disables the button with a visible reason: %s', async (_name, overrides, pattern) => {
    mockApi({'ingestion/status': {body: status(overrides as Partial<IngestionStatus>)}, 'ingestion/runs/5': {body: {run: run()}}})
    renderCard()
    expect(await screen.findByRole('button', {name: 'Ingest latest data'})).toBeDisabled()
    expect(screen.getByRole('note')).toHaveTextContent(pattern)
  })

  it('confirms what will be ingested, then posts once with an Idempotency-Key', async () => {
    const user = userEvent.setup()
    const {calls} = mockApi({'ingestion/status': {body: status()}, 'ingestion/runs': {status: 202, body: {run: run({status: 'PENDING'})}}})
    renderCard()
    await user.click(await screen.findByRole('button', {name: 'Ingest latest data'}))
    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent('08 Oct 2026, 1 file; DB currently has data through 07 Oct')
    expect(calls.some((c) => c.init?.method === 'POST')).toBe(false)  // nothing is sent before the confirmation
    await user.click(within(dialog).getByRole('button', {name: 'Start ingestion'}))
    await waitFor(() => expect(calls.filter((c) => c.init?.method === 'POST')).toHaveLength(1))
    const post = calls.find((c) => c.init?.method === 'POST')!
    expect(post.url).toContain('/ingestion/runs')
    expect(new Headers(post.init!.headers).get('Idempotency-Key')).toMatch(/\S{8,}/)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('reuses the Idempotency-Key when a network failure makes a retry ambiguous, and uses a new one after a definite answer', async () => {
    const user = userEvent.setup()
    let attempt = 0
    const {calls} = mockApi({
      'ingestion/status': {body: status()},
      'ingestion/runs': () => {
        attempt += 1
        if (attempt === 1) throw new TypeError('Failed to fetch')
        if (attempt === 2) return {status: 202, body: {run: run({status: 'PENDING'})}}
        return {status: 409, error: {code: 'RUN_ALREADY_ACTIVE', message: 'An ingestion run is already active.'}}
      },
    })
    renderCard()
    const keys = () => calls.filter((c) => c.init?.method === 'POST').map((c) => new Headers(c.init!.headers).get('Idempotency-Key'))
    await user.click(await screen.findByRole('button', {name: 'Ingest latest data'}))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', {name: 'Start ingestion'}))
    await waitFor(() => expect(keys()).toHaveLength(1))
    await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument())
    await user.click(screen.getByRole('button', {name: 'Ingest latest data'}))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', {name: 'Start ingestion'}))
    await waitFor(() => expect(keys()).toHaveLength(2))
    expect(keys()[1]).toBe(keys()[0])
  })

  it('shows the reasons of a 422 PREFLIGHT_NOT_GREEN', async () => {
    const user = userEvent.setup()
    mockApi({'ingestion/status': {body: status()}, 'ingestion/runs': {status: 422, error: {code: 'PREFLIGHT_NOT_GREEN', message: 'The ingestion machine is not ready.', details: {reasons: ['TWS is not ready: nothing is listening', 'Disk is not ready: 1.0 GB free']}}}})
    renderCard()
    await user.click(await screen.findByRole('button', {name: 'Ingest latest data'}))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', {name: 'Start ingestion'}))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('TWS is not ready: nothing is listening')
    expect(alert).toHaveTextContent('Disk is not ready: 1.0 GB free')
  })

  it('explains a 409 RUN_ALREADY_ACTIVE and a 503 INGESTION_DISABLED on start', async () => {
    const user = userEvent.setup()
    let code = 'RUN_ALREADY_ACTIVE'
    mockApi({'ingestion/status': {body: status()}, 'ingestion/runs': () => ({status: code === 'RUN_ALREADY_ACTIVE' ? 409 : 503, error: {code, message: 'raw'}})})
    renderCard()
    await user.click(await screen.findByRole('button', {name: 'Ingest latest data'}))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', {name: 'Start ingestion'}))
    expect(await screen.findByRole('alert')).toHaveTextContent(/already active/i)
    code = 'INGESTION_DISABLED'
    await user.click(screen.getByRole('button', {name: 'Ingest latest data'}))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', {name: 'Start ingestion'}))
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/not enabled/i))
  })

  it('shows a calm notice, not an error wall, when ingestion is disabled or the user is not staff', async () => {
    mockApi({'ingestion/status': {status: 503, error: {code: 'INGESTION_DISABLED', message: 'off'}}})
    const first = renderCard()
    expect(await screen.findByText(/not enabled on this deployment/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', {name: 'Ingest latest data'})).not.toBeInTheDocument()
    first.unmount()
    mockApi({'ingestion/status': {status: 403, error: {code: 'ADMIN_REQUIRED', message: 'staff'}}})
    renderCard()
    expect(await screen.findByText(/staff/i)).toBeInTheDocument()
  })

  it('treats a malformed status payload as unavailable instead of crashing the page', async () => {
    mockApi({'ingestion/status': {body: []}})
    renderCard()
    expect(await screen.findByText(/unexpected response/i)).toBeInTheDocument()
  })

  it('contains a rendering crash inside the card', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    mockApi({'ingestion/status': {body: {...status(), runner: {online: true}, checks: {tws: {ok: true, detail: {not: 'a string'}}}}}})
    renderCard()
    expect(await screen.findByText(/could not be displayed|NetBird/i)).toBeInTheDocument()
    consoleError.mockRestore()
  })

  it('shows a retryable error for unexpected failures without breaking the page', async () => {
    mockApi({'ingestion/status': {status: 500, error: {code: 'BOOM', message: 'server exploded'}}})
    renderCard()
    expect(await screen.findByText(/server exploded/)).toBeInTheDocument()
    expect(screen.getByRole('button', {name: /retry/i})).toBeInTheDocument()
  })

  it('shows progress, the phase exactly as given, and a log tail during a run', async () => {
    const active = run({progress: {session_index: 2, session_total: 4, session: '2026-10-09', phase: 'SOME_NEW_PHASE', fraction: 0.5, rows: 10}})
    const events = Array.from({length: 15}, (_, i) => ({seq: i + 1, level: i === 14 ? 'WARN' : 'INFO', step: 'step', message: `log line ${i + 1}`, data: {}, ts: '2026-10-08T10:00:00Z'}))
    mockApi({'ingestion/status': {body: status({active_run: active})}, 'ingestion/runs/5': {body: {run: {...active, events}}}})
    renderCard()
    const bar = await screen.findByRole('progressbar')
    expect(bar).toHaveAttribute('value', '38')   // (2 - 1 + 0.5) / 4 = 37.5 %
    expect(screen.getByText(/SOME_NEW_PHASE/)).toBeInTheDocument()
    expect(screen.getByText(/session 2 of 4/i)).toBeInTheDocument()
    const log = await screen.findByRole('list', {name: 'Ingestion log'})
    expect(within(log).getByText(/log line 15/)).toBeInTheDocument()
    expect(within(log).queryByText(/log line 1$/)).not.toBeInTheDocument()  // only the tail is shown
  })

  it('shows the error code and message for a failed run', async () => {
    const failed = run({status: 'FAILED', error_code: 'TWS_UNAVAILABLE', message: 'TWS/Gateway did not complete the API handshake', finished_at: '2026-10-08T10:05:00Z'})
    mockApi({'ingestion/status': {body: status({last_run: failed})}, 'ingestion/runs/5': {body: {run: failed}}})
    renderCard()
    expect(await screen.findByText('TWS_UNAVAILABLE')).toBeInTheDocument()
    expect(screen.getByText(/did not complete the API handshake/)).toBeInTheDocument()
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument()
  })

  it('tells the operator to re-run after an uncertain run', async () => {
    const uncertain = run({status: 'UNCERTAIN', message: 'The runner stopped reporting during INGESTING', finished_at: '2026-10-08T10:05:00Z'})
    mockApi({'ingestion/status': {body: status({last_run: uncertain})}, 'ingestion/runs/5': {body: {run: uncertain}}})
    renderCard()
    expect(await screen.findByText(/outcome is unknown/i)).toBeInTheDocument()
    expect(screen.getByText(/run the ingestion again/i)).toBeInTheDocument()
  })

  it('summarises a completed run', async () => {
    const done = run({status: 'COMPLETED', finished_at: '2026-10-08T10:05:00Z', summary: {dates_ingested: ['2026-10-08'], dates_skipped: [], rows_by_date: {'2026-10-08': 1234567}, db_latest_after: '2026-10-08'}})
    mockApi({'ingestion/status': {body: status({last_run: done})}, 'ingestion/runs/5': {body: {run: done}}})
    renderCard()
    expect(await screen.findByText(new RegExp(`${(1234567).toLocaleString().replaceAll('.', '\.')} rows`))).toBeInTheDocument()
  })
})
