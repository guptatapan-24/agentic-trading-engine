import {Component, useRef, useState, type ReactNode} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {ApiError, mutationOptions, request} from '../../api/client'
import {queries} from '../../api/queries'
import type {IngestionProgress, IngestionRun, IngestionStatus} from '../../api/types'
import {ConfirmActionDialog, ErrorState, Skeleton, StatusBadge, TerminalPanel, formatDateTime} from '../../components/ui'

const CHECKS = [['netbird', 'NetBird'], ['tws', 'TWS'], ['dropbox', 'Dropbox'], ['disk', 'Disk']] as const
const LOG_TAIL = 12

const clamp = (value: number) => Math.min(1, Math.max(0, Number.isFinite(value) ? value : 0))

/** Overall progress across all sessions: (session_index - 1 + fraction) / session_total, kept within 0..1. */
export function overallProgress(progress?: IngestionProgress | null): number {
  const total = Number(progress?.session_total || 0)
  if (total <= 0) return 0
  return clamp((Number(progress?.session_index || 0) - 1 + clamp(Number(progress?.fraction || 0))) / total)
}

/** "2026-10-08" -> "08 Oct 2026". Built in UTC so the day never shifts with the browser's timezone. */
export function formatDay(value: string, withYear = true): string {
  const [year, month, day] = value.split('-').map(Number)
  return new Date(Date.UTC(year, month - 1, day)).toLocaleDateString('en-GB', {
    day: '2-digit', month: 'short', ...(withYear ? {year: 'numeric'} : {}), timeZone: 'UTC',
  })
}

export function confirmText(status: IngestionStatus): string {
  const count = status.pending_dates.length
  const days = status.pending_dates.map((day) => formatDay(day)).join(', ')
  const through = status.latest_db_date ? `DB currently has data through ${formatDay(status.latest_db_date, false)}` : 'DB has no data yet'
  return `${days}, ${count} file${count === 1 ? '' : 's'}; ${through}`
}

/** Why the button is disabled, or null when it can be used. Most fundamental reason first. */
export function disabledReason(status: IngestionStatus): string | null {
  if (!status.runner.online) return 'The ingestion runner is offline. Start it on the ingestion machine.'
  const red = CHECKS.map(([key, label]) => {
    const check = status.checks[key]
    if (!check) return `${label} check has not been reported by the runner.`
    return check.ok ? null : `${label} is red: ${check.detail || 'check failed'}`
  }).filter(Boolean)
  if (red.length) return red.join(' ')
  if (status.active_run) return `A run is already running (${status.active_run.status}).`
  if (status.pending_dates.length === 0) return 'Nothing new to ingest: Dropbox has no sessions newer than the database.'
  if (!status.can_start) return status.blocked_reasons.join(' ') || 'The backend reports that ingestion cannot start right now.'
  return null
}

function startErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === 'RUN_ALREADY_ACTIVE') return 'A run is already active. Its progress is shown below.'
    if (error.code === 'INGESTION_DISABLED' || error.status === 503) return 'NFO data ingestion is not enabled on this deployment.'
    if (error.code === 'PREFLIGHT_NOT_GREEN') {
      const reasons = (error.details as {reasons?: string[]} | null)?.reasons || []
      return ['Not ready to ingest:', ...reasons].join('\n')
    }
  }
  return error instanceof Error ? error.message : 'Could not start the ingestion.'
}

/** The backend payload is untrusted input: anything that is not shaped like a status is treated as unavailable. */
function normalizeStatus(raw: unknown): IngestionStatus | null {
  const value = raw as Partial<IngestionStatus> | null
  if (!value || typeof value !== 'object' || !value.runner || typeof value.runner !== 'object') return null
  return {
    ...(value as IngestionStatus),
    checks: value.checks && typeof value.checks === 'object' ? value.checks : {},
    pending_dates: Array.isArray(value.pending_dates) ? value.pending_dates : [],
    blocked_reasons: Array.isArray(value.blocked_reasons) ? value.blocked_reasons : [],
    active_run: value.active_run && typeof value.active_run === 'object' ? value.active_run : null,
    last_run: value.last_run && typeof value.last_run === 'object' ? value.last_run : null,
  }
}

/** Whatever goes wrong inside the card must never take the rest of the System page down with it. */
class CardBoundary extends Component<{children: ReactNode}, {failed: boolean}> {
  state = {failed: false}
  static getDerivedStateFromError() { return {failed: true} }
  render() {
    if (!this.state.failed) return this.props.children
    return <TerminalPanel id="nfo-ingestion" title="NFO data ingestion"><p className="inline-note">NFO data ingestion could not be displayed. The rest of this page is unaffected.</p></TerminalPanel>
  }
}

export function IngestionCard() {
  return <CardBoundary><IngestionCardContent /></CardBoundary>
}

function IngestionCardContent() {
  const queryClient = useQueryClient()
  const status = useQuery(queries.ingestionStatus())
  const activeRun = status.data?.active_run || null
  const shownRun = activeRun || status.data?.last_run || null
  const detail = useQuery(queries.ingestionRun(shownRun?.id, Boolean(activeRun)))
  const [confirmOpen, setConfirmOpen] = useState(false)
  // One key per user action. It is only replaced after a definite answer from the server, so a retry after a
  // dropped connection (where the first request may have landed) cannot start a second run.
  const keyRef = useRef<string | null>(null)

  const start = useMutation({
    mutationFn: () => request<{run: IngestionRun}>('ingestion/runs/', mutationOptions('POST', {}, true, keyRef.current || undefined)),
    onSuccess: async () => {
      keyRef.current = null
      setConfirmOpen(false)
      await queryClient.invalidateQueries({queryKey: ['ingestion-status']})
    },
    onError: async (error) => {
      if (error instanceof ApiError && error.status !== 0) keyRef.current = null
      setConfirmOpen(false)
      await queryClient.invalidateQueries({queryKey: ['ingestion-status']})
    },
  })
  const openConfirm = () => {
    if (!keyRef.current) keyRef.current = crypto.randomUUID()
    start.reset()
    setConfirmOpen(true)
  }

  if (status.isLoading) return <TerminalPanel id="nfo-ingestion" title="NFO data ingestion"><Skeleton lines={4} /></TerminalPanel>
  if (status.isError) {
    const code = status.error instanceof ApiError ? status.error.status : 0
    if (code === 503) return <TerminalPanel id="nfo-ingestion" title="NFO data ingestion" badge={<StatusBadge status="DISABLED" tone="neutral" />}><p className="inline-note">NFO data ingestion is not enabled on this deployment.</p></TerminalPanel>
    if (code === 401 || code === 403) return <TerminalPanel id="nfo-ingestion" title="NFO data ingestion"><p className="inline-note">Sign in as a staff user to manage NFO data ingestion.</p></TerminalPanel>
    return <TerminalPanel id="nfo-ingestion" title="NFO data ingestion"><ErrorState title="Ingestion status is unavailable" error={status.error} onRetry={() => void status.refetch()} compact /></TerminalPanel>
  }

  const data = normalizeStatus(status.data)
  if (!data) return <TerminalPanel id="nfo-ingestion" title="NFO data ingestion"><p className="inline-note">NFO data ingestion returned an unexpected response and is unavailable.</p></TerminalPanel>
  const reason = disabledReason(data)
  const online = data.runner.online
  const run = detail.data || shownRun
  const events = (Array.isArray(detail.data?.events) ? detail.data!.events! : []).slice(-LOG_TAIL)
  const percent = Math.round(overallProgress(activeRun?.progress) * 100)
  const progress = activeRun?.progress || {}

  return <TerminalPanel id="nfo-ingestion" title="NFO data ingestion"
    description="Downloads the day's NFO data, enriches it with TWS and publishes it to the remote database. The work runs on the ingestion machine, not in this server."
    badge={<StatusBadge status={online ? 'ONLINE' : 'OFFLINE'} tone={online ? 'positive' : 'critical'} />}>
    <div className="page-stack">
      <ul aria-label="Ingestion checks" className="ingestion-checks" style={{listStyle: 'none', margin: 0, padding: 0, display: 'grid', gap: 8}}>
        <li style={{display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap'}}>
          <StatusBadge status={online ? 'OK' : 'OFFLINE'} tone={online ? 'positive' : 'critical'} /><strong>Runner</strong>
          <span>{online ? [data.runner.runner_id, data.runner.version && `v${data.runner.version}`, `seen ${formatDateTime(data.runner.last_heartbeat_at)}`].filter(Boolean).join(' · ') : data.runner.last_heartbeat_at ? `last seen ${formatDateTime(data.runner.last_heartbeat_at)}` : 'no heartbeat received'}</span>
        </li>
        {CHECKS.map(([key, label]) => {
          const check = data.checks[key]
          return <li key={key} style={{display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap'}}>
            <StatusBadge status={check?.ok ? 'OK' : 'FAILED'} tone={check?.ok ? 'positive' : 'critical'} /><strong>{label}</strong>
            <span>{check ? check.detail : 'not reported'}</span>
          </li>
        })}
      </ul>

      <dl className="detail-list">
        <div><dt>Database latest session</dt><dd>{data.latest_db_date ? formatDay(data.latest_db_date) : '—'}</dd></div>
        <div><dt>Dropbox newest file</dt><dd>{data.dropbox_newest_date ? formatDay(data.dropbox_newest_date) : '—'}</dd></div>
        <div><dt>Pending dates</dt><dd>{data.pending_dates.length ? data.pending_dates.map((day) => <span key={day} style={{marginRight: 10}}>{formatDay(day)}</span>) : 'None'}</dd></div>
      </dl>

      <div className="system-actions">
        <button className="button-primary" disabled={Boolean(reason) || start.isPending} onClick={openConfirm}>Ingest latest data</button>
      </div>
      {reason && <p className="inline-note" role="note">{reason}</p>}
      {start.isError && <div className="inline-warning" role="alert"><StatusBadge status="ERROR" /><div style={{whiteSpace: 'pre-line'}}>{startErrorMessage(start.error)}</div></div>}

      {activeRun && <section aria-label="Ingestion progress" className="page-stack">
        <progress max={100} value={percent} aria-label="Overall progress" style={{width: '100%'}} />
        <p>
          <strong>{percent}%</strong> · {activeRun.status} · Phase: <code>{progress.phase || 'waiting for the runner'}</code>
          {progress.session_total ? <> · Session {progress.session_index || 0} of {progress.session_total}{progress.session && progress.session !== '-' ? ` (${progress.session})` : ''}</> : null}
          {progress.rows ? ` · ${progress.rows.toLocaleString()} rows` : ''}
        </p>
      </section>}

      {run && !activeRun && <RunOutcome run={run} />}

      {events.length > 0 && <ol aria-label="Ingestion log" style={{listStyle: 'none', margin: 0, padding: 0, maxHeight: 220, overflow: 'auto', fontFamily: 'monospace', fontSize: 12}}>
        {events.map((event) => <li key={event.seq}><span>{formatDateTime(event.ts)}</span> <strong>{event.level}</strong> <span>{event.step}:</span> <span>{event.message}</span></li>)}
      </ol>}
    </div>
    <ConfirmActionDialog open={confirmOpen} title="Ingest latest NFO data?" description={confirmText(data)} confirmLabel="Start ingestion"
      requireReason={false} danger={false} pending={start.isPending} onClose={() => setConfirmOpen(false)} onConfirm={() => start.mutate()} />
  </TerminalPanel>
}

function RunOutcome({run}: {run: IngestionRun}) {
  const summary = run.summary || {}
  const rows = Object.values(summary.rows_by_date || {}).reduce((sum, value) => sum + Number(value), 0)
  return <section aria-label="Last run" className="page-stack">
    <p><StatusBadge status={run.status} /> Last run #{run.id}{run.finished_at ? ` finished ${formatDateTime(run.finished_at)}` : ''}{run.late_completion ? ' (reported after the runner reconnected)' : ''}</p>
    {run.status === 'COMPLETED' && <p>Ingested {(summary.dates_ingested || []).map((day) => formatDay(day)).join(', ') || 'nothing'} ({rows.toLocaleString()} rows){summary.dates_skipped?.length ? `; already complete: ${summary.dates_skipped.map((day) => formatDay(day)).join(', ')}` : ''}.</p>}
    {run.status === 'NOTHING_TO_DO' && <p>There was nothing new to ingest.</p>}
    {run.status === 'FAILED' && <p>Failed: <code>{run.error_code}</code> <span>{run.message}</span></p>}
    {run.status === 'UNCERTAIN' && <><p>The outcome is unknown: the runner stopped reporting before it could confirm the result. {run.message}</p><p>Check the data, then run the ingestion again. Re-running is safe: sessions already complete are skipped.</p></>}
  </section>
}
