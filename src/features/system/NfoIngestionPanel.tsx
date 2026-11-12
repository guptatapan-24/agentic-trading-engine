import {useMutation, useQuery} from '@tanstack/react-query'
import {Play, SearchCheck} from 'lucide-react'
import {mutationOptions, request} from '../../api/client'
import {queries} from '../../api/queries'
import type {NfoIngestionRunStarted, NfoIngestionSession, NfoIngestionState, NfoIngestionStatus} from '../../api/types'
import {DataTable, ErrorState, Skeleton, StatusBadge, TerminalMetric, TerminalPanel, formatDateTime, formatNumber} from '../../components/ui'
import type {StatusTone} from '../../components/ui/StatusBadge'

const STATE_TONE: Record<NfoIngestionState, StatusTone> = {
  UP_TO_DATE: 'positive', BEHIND: 'warning', FAILED: 'critical', EMPTY: 'neutral', UNAVAILABLE: 'warning',
}
const STATE_LABEL: Record<NfoIngestionState, string> = {
  UP_TO_DATE: 'Up to date', BEHIND: 'Behind', FAILED: 'Failed', EMPTY: 'No data yet', UNAVAILABLE: 'Status unavailable',
}
const SESSION_TONE = (state: string): StatusTone => state === 'COMPLETE' ? 'positive' : state.startsWith('FAILED') ? 'critical' : 'warning'

const columns = [
  {id: 'session', header: 'Session', cell: (item: NfoIngestionSession) => <strong>{item.session}</strong>},
  {id: 'state', header: 'State', cell: (item: NfoIngestionSession) => <StatusBadge status={item.state === 'COMPLETE' ? 'Ingested' : item.state} tone={SESSION_TONE(item.state)} />},
  {id: 'rows', header: 'Rows', cell: (item: NfoIngestionSession) => item.state === 'COMPLETE' ? formatNumber(item.rows, 0) : '—'},
  {id: 'when', header: 'Completed', cell: (item: NfoIngestionSession) => formatDateTime(item.completed_at)},
  {id: 'error', header: 'Error', cell: (item: NfoIngestionSession) => item.error_category || '—'},
]

function errorText(error: unknown) {
  return error instanceof Error ? error.message : 'The request failed.'
}

// For when the nightly run fell behind: runs the same ingestion command, with the same guardrails, now.
function ManualIngestion({data, onStarted}: {data: NfoIngestionStatus; onStarted: () => Promise<unknown>}) {
  const run = useMutation({
    mutationFn: (body: {session?: string; dry_run?: boolean}) =>
      request<NfoIngestionRunStarted>('data-providers/nfo-ingestion/run/', mutationOptions('POST', body, true)),
    onSettled: async () => {await onStarted()},
  })
  const manual = data.manual
  const missing = data.missing_sessions ?? []
  const active = manual?.run_active === true
  const daytime = manual?.window_open === false && manual?.daytime_allowed === true
  const windowClosed = manual?.window_open === false && !daytime
  const blocked = active || run.isPending
  const enabled = manual?.enabled_strategies
  const reason = active ? 'An ingestion run is in progress.'
    : windowClosed ? `Ingestion runs ${manual?.window ?? '16:30-08:30 IST'} so it never shares the gateway with trading${enabled ? `; ${enabled} strategy(ies) are enabled — pause them to ingest now` : ''}. A check works any time.`
    : manual?.run_active == null && manual ? 'The run state cannot be read right now.'
    : daytime ? 'Daytime run allowed: no strategy is enabled. If one is enabled while the run is going, the run stops at its next request.' : null
  const started = run.data
  return <section className="page-stack" aria-label="Manual ingestion">
    <h3>Manual ingestion</h3>
    <p className="inline-note">The nightly run catches up by itself. Use these only when it has fallen behind: they run the same command with the same checks, and re-running an ingested session changes nothing.</p>
    {missing.length ? <p>Behind: {missing.join(', ')}</p> : null}
    <div className="system-actions">
      <button className="button-primary" disabled={blocked || windowClosed} onClick={() => run.mutate({})}><Play />Run catch-up now</button>
      {missing.map((session) => <button key={session} className="button-secondary" disabled={blocked || windowClosed}
        onClick={() => run.mutate({session})}><Play />Ingest {session}</button>)}
      <button className="button-secondary" disabled={blocked} onClick={() => run.mutate({dry_run: true})}><SearchCheck />Check (dry run)</button>
    </div>
    {active ? <p role="status"><StatusBadge status="Running" tone="warning" /> An ingestion run is in progress; this panel refreshes until it finishes.</p>
      : reason ? <p className="inline-note">{reason}</p> : null}
    {started ? <p role="status">Started {started.dry_run ? 'a check' : started.mode === 'session' ? `ingesting ${started.session}` : 'a catch-up run'}. The result appears under "Last run" when it finishes.</p> : null}
    {run.isError ? <p role="alert">Not started: {errorText(run.error)}</p> : null}
  </section>
}

export function NfoIngestionPanel() {
  const base = queries.nfoIngestion()
  const status = useQuery({...base, refetchInterval: (query) => query.state.data?.manual?.run_active ? 15000 : false})
  const data = status.data
  const recent = data?.recent ?? []
  const badge = status.isError ? <StatusBadge status="Status unavailable" tone="warning" />
    : data ? <StatusBadge status={STATE_LABEL[data.state] ?? 'Unknown'} tone={STATE_TONE[data.state] ?? 'neutral'} /> : undefined
  return (
    <TerminalPanel id="nfo-ingestion" title="Options data ingestion" badge={badge}
      description="Nightly NFO index-option data loaded into the market-data database, read from the ingestion's own ledger. Manual runs are for when the nightly run has fallen behind.">
      {status.isLoading ? <Skeleton lines={4} /> : status.isError ? (
        <ErrorState title="Ingestion status is unavailable" error={status.error} onRetry={() => void status.refetch()} compact />
      ) : data ? (
        <div className="page-stack">
          <p role="status">{data.message}</p>
          {data.available && data.latest_session ? (
            <section className="metric-grid" aria-label="Latest ingestion">
              <TerminalMetric label="Latest ingested session" value={data.latest_session} />
              <TerminalMetric label="Rows loaded" value={formatNumber(data.latest_rows, 0)} />
              <TerminalMetric label="Completed" value={formatDateTime(data.latest_completed_at)} />
              <TerminalMetric label="Expected by now" value={data.expected_session} />
            </section>
          ) : null}
          {data.last_run ? <p>Last {data.last_run.manual ? (data.last_run.dry_run ? 'manual check' : 'manual run') : 'nightly run'} ({data.last_run.run_date || '—'}{data.last_run.manual ? '' : `, attempt ${data.last_run.attempt ?? 1}`}): {data.last_run.status === 'OK' ? 'completed' : `stopped (${data.last_run.code || `exit ${data.last_run.exit_code}`})`}{data.last_run.sessions.length ? `, ingested ${data.last_run.sessions.join(', ')}` : ''}{data.last_run.skipped?.length ? `, skipped weekend session ${data.last_run.skipped.join(', ')}` : ''}{data.last_run.message ? ` — ${data.last_run.message}` : ''}</p> : null}
          {data.failure ? <p role="alert">Latest failure: session {data.failure.session} ({data.failure.error_category || data.failure.state}).</p> : null}
          {data.available ? <ManualIngestion data={data} onStarted={() => status.refetch()} /> : null}
          {recent.length ? <><h3>Recent sessions</h3><DataTable rows={recent} columns={columns} getRowKey={(item) => item.session} emptyTitle="No sessions" /></> : null}
        </div>
      ) : null}
    </TerminalPanel>
  )
}
