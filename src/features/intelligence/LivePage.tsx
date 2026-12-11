import {useMemo, useState} from 'react'
import {useMutation, useQuery} from '@tanstack/react-query'
import {ApiError, mutationOptions, request} from '../../api/client'
import {DataTable, EmptyState, ErrorState, PageHeader, Skeleton, StatusBadge, TerminalMetric, TerminalPanel} from '../../components/ui'
import {IntelligenceTabs} from './IntelligenceTabs'
import {intelligenceQueries} from './queries'
import {signedMoney} from './format'
import {ExplainView, ReasonList, SourceLabel, VerdictChip} from './story'
import {Term} from './Term'
import {formatIst} from './time'
import type {LiveAlertRow, LiveCommentary, OpenEpisodeRow, StoryNow} from './types'
import './intelligence.css'

const tone = (value: string | number | null | undefined) => (Number(value) > 0 ? 'positive-text' : Number(value) < 0 ? 'negative-text' : '')

function Sparkline({points}: {points: {t: string; mark_pnl: string | null}[]}) {
  const values = points.map((point) => Number(point.mark_pnl)).filter((value) => Number.isFinite(value))
  if (values.length < 2) return <small>Not enough points yet for a chart.</small>
  const min = Math.min(...values, 0)
  const max = Math.max(...values, 0)
  const span = max - min || 1
  const path = values.map((value, index) => `${(index / (values.length - 1)) * 300},${60 - ((value - min) / span) * 56 - 2}`).join(' ')
  const zero = 60 - ((0 - min) / span) * 56 - 2
  return <svg viewBox="0 0 300 60" role="img" aria-label="Open mark P&L over time" width="100%" height="80" preserveAspectRatio="none">
    <line x1="0" x2="300" y1={zero} y2={zero} stroke="currentColor" strokeOpacity="0.3" strokeDasharray="4 3" />
    <polyline fill="none" stroke="currentColor" strokeWidth="1.5" points={path} />
  </svg>
}

/** Whether an alert is still active. Uses the backend's life-cycle fields when present; without them every alert counts as active. */
export function isAlertActive(alert: LiveAlertRow) {
  if (typeof alert.active === 'boolean') return alert.active
  if (alert.status) return alert.status.toUpperCase() === 'ACTIVE'
  if (alert.cleared_at !== undefined) return !alert.cleared_at
  return true
}

function AlertItem({alert, active}: {alert: LiveAlertRow; active: boolean}) {
  return <li><StatusBadge status={alert.severity} tone={alert.severity === 'HIGH' ? 'critical' : alert.severity === 'MEDIUM' ? 'warning' : 'neutral'} /> {alert.text}{' '}
    <small title={`${alert.rule_id.replaceAll('_', ' ').toLowerCase()}, seen ${alert.occurrences} times`}>
      ({active ? `active since ${formatIst(alert.first_seen)}` : `cleared ${formatIst(alert.cleared_at ?? alert.last_seen)}`})
    </small></li>
}

function AlertList({alerts}: {alerts: LiveAlertRow[]}) {
  if (!alerts.length) return <EmptyState title="No alerts" description="Alerts are templated rules (strike proximity, adverse excursion, stale prices, unfilled legs, manual orders). None have fired." />
  const active = alerts.filter(isAlertActive)
  const cleared = alerts.filter((alert) => !isAlertActive(alert))
  return <>
    {active.length ? <ul className="intel-alert-list" aria-label="Active alerts">{active.map((alert) => <AlertItem key={alert.id} alert={alert} active />)}</ul> : <p className="intel-muted">No active alerts.</p>}
    {cleared.length > 0 && <details className="intel-fold"><summary>{cleared.length} cleared alert{cleared.length === 1 ? '' : 's'}</summary>
      <ul className="intel-alert-list" aria-label="Cleared alerts">{cleared.map((alert) => <AlertItem key={alert.id} alert={alert} active={false} />)}</ul>
    </details>}
  </>
}

function HappeningNow({story}: {story?: StoryNow | null}) {
  if (!story || (!story.headline && !(story.reasons ?? []).length)) return null
  return <TerminalPanel id="intelligence-live-now" title="What's happening now" collapsible={false} className="intel-section-primary">
    <div className="intel-now">
      <div className="intel-verdict-meta">{story.verdict?.code && <VerdictChip code={story.verdict.code} soFar />}<SourceLabel source="TEMPLATE" /></div>
      {story.headline && <p className="intel-headline">{story.headline}</p>}
      {(story.reasons ?? []).length > 0 && <ReasonList items={(story.reasons ?? []).slice(0, 3)} />}
    </div>
  </TerminalPanel>
}

function StrikeDistance({item}: {item: {symbol: string; strike: number; right: string; distance_pct: number}}) {
  const distance = Math.abs(Number(item.distance_pct))
  // Full bar at 5% or more away; closer means shorter and warmer.
  const width = Number.isFinite(distance) ? Math.max(4, Math.min(100, (distance / 5) * 100)) : 0
  const level = distance < 0.5 ? 'intel-bar-critical' : distance < 1.5 ? 'intel-bar-warning' : ''
  return <li className="intel-strike-row">
    <span className="mono">{item.right === 'C' ? 'Call' : 'Put'} {item.strike}: {item.distance_pct}% away</span>
    <span className={`intel-bar ${level}`} role="img" aria-label={`${distance}% from the short strike`}><span style={{width: `${width}%`}} /></span>
  </li>
}

function LiveDetail({episodeId}: {episodeId: number}) {
  const live = useQuery(intelligenceQueries.live(episodeId))
  const [commentary, setCommentary] = useState<LiveCommentary | null>(null)
  const ask = useMutation({
    mutationFn: () => request<LiveCommentary>(`intelligence/episodes/${episodeId}/live-commentary/`, mutationOptions('POST', {}, true)),
    onSuccess: (data) => setCommentary(data),
  })
  if (live.isLoading) return <Skeleton lines={5} />
  if (live.isError) return <ErrorState error={live.error} compact />
  const data = live.data
  if (!data) return null
  const latest = data.latest
  const strikes = latest?.distances.short_strikes ?? []
  return <>
    <HappeningNow story={data.story_now} />
    <div className="metric-grid">
      <TerminalMetric label="Open mark P&L" value={<span className={tone(latest?.mark_pnl)}>{latest?.mark_pnl ? signedMoney(latest.mark_pnl, data.episode.currency) : '—'}</span>} helper={latest ? `as of ${formatIst(latest.observed_at)} IST` : 'waiting for fresh prices'} trend={Number(latest?.mark_pnl) > 0 ? 'positive' : Number(latest?.mark_pnl) < 0 ? 'negative' : 'neutral'} />
      <TerminalMetric label="Of max profit / max loss" value={latest ? `${latest.pct_of_max_profit ?? '—'}% / ${latest.pct_of_max_loss ?? '—'}%` : '—'} helper="from entry-time model values" />
      <TerminalMetric label="Worst / best so far (bps)" value={latest ? `${latest.mae_bps_so_far ?? '—'} / ${latest.mfe_bps_so_far ?? '—'}` : '—'} helper="from live snapshots, not bar highs and lows" />
      <TerminalMetric label="Days to expiry" value={latest?.distances.dte !== undefined ? String(latest.distances.dte) : '—'} helper={latest?.distances.breakeven_lower ? `breakevens ${latest.distances.breakeven_lower} / ${latest.distances.breakeven_upper}` : undefined} />
    </div>
    <TerminalPanel id="intelligence-live-chart" title="Open mark P&L"><Sparkline points={data.series} /></TerminalPanel>
    {strikes.length > 0 && <TerminalPanel id="intelligence-live-strikes" title="Distance of the underlying to short strikes">
      <ul className="intel-alert-list">{strikes.map((item) => <StrikeDistance key={item.symbol} item={item} />)}</ul>
      <small>How far the price is from each <Term term="Short strike">strike you sold</Term>; a shorter bar means closer.</small>
    </TerminalPanel>}
    {latest && Object.keys(latest.distances).some((key) => ['sma_gap', 'rsi_distance_to_exit', 'distance_to_donchian_lower'].includes(key)) && <TerminalPanel id="intelligence-live-exit" title="Distance to the exit rule"><dl className="detail-list">
      {typeof latest.distances.sma_gap === 'number' && <div><dt>Fast − slow average</dt><dd className="mono">{String(latest.distances.sma_gap)}</dd></div>}
      {typeof latest.distances.rsi_distance_to_exit === 'number' && <div><dt>RSI distance to exit</dt><dd className="mono">{String(latest.distances.rsi_distance_to_exit)}</dd></div>}
      {typeof latest.distances.distance_to_donchian_lower === 'number' && <div><dt>Distance to lower channel</dt><dd className="mono">{String(latest.distances.distance_to_donchian_lower)}</dd></div>}
    </dl></TerminalPanel>}
    <TerminalPanel id="intelligence-live-alerts" title="Alerts"><AlertList alerts={data.alerts} /></TerminalPanel>
    <TerminalPanel id="intelligence-live-commentary" title="Explain so far (AI, on demand)">
      <div className="row-actions"><button className="button-secondary" disabled={ask.isPending || !latest} onClick={() => ask.mutate()}>{ask.isPending ? 'Asking…' : 'Explain so far'}</button></div>
      {ask.isError && <ErrorState title="No commentary" error={ask.error instanceof ApiError ? new Error(ask.error.message) : ask.error} compact />}
      {commentary && <>
        <ExplainView explain={commentary.explain} soFar />
        <p><strong>{commentary.label}</strong></p>
        {commentary.commentary && <p>{commentary.commentary}</p>}
        {(commentary.watch_items ?? []).length > 0 && <ul>{commentary.watch_items.map((item) => <li key={item}>{item}</li>)}</ul>}
      </>}
    </TerminalPanel>
    {data.notes.map((note) => <small key={note}>{note}</small>)}
  </>
}

export function LivePage() {
  const open = useQuery(intelligenceQueries.openEpisodes())
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const rows = useMemo(() => open.data ?? [], [open.data])
  const activeId = selectedId ?? rows[0]?.id ?? null
  const columns = [
    {id: 'strategy', header: 'Strategy', cell: (row: OpenEpisodeRow) => <div className="primary-cell"><strong>{row.instance_name}</strong><span>{row.instrument} · {row.direction.replace('_', ' ')}</span></div>},
    {id: 'mode', header: 'Mode', cell: (row: OpenEpisodeRow) => <StatusBadge status={row.execution_mode} />},
    {id: 'opened', header: 'Opened (IST)', cell: (row: OpenEpisodeRow) => formatIst(row.opened_at)},
    {id: 'pnl', header: 'Open mark P&L', align: 'right' as const, className: 'mono', cell: (row: OpenEpisodeRow) => row.latest?.mark_pnl ? <span className={tone(row.latest.mark_pnl)}>{signedMoney(row.latest.mark_pnl, row.currency)}</span> : '—'},
    {id: 'alerts', header: 'Alerts', align: 'right' as const, cell: (row: OpenEpisodeRow) => row.alerts.total ? <StatusBadge status={`${row.alerts.total}${row.alerts.high ? ` · ${row.alerts.high} high` : ''}`} tone={row.alerts.high ? 'critical' : 'warning'} /> : '—'},
  ]
  return <>
    <PageHeader eyebrow="Intelligence" title="Live" description="Trades open right now: P&L now, how close the price is to your sold strikes, and active warnings. The numbers and alerts are deterministic; nothing here places or changes an order." />
    <IntelligenceTabs />
    {open.isError && <ErrorState title="Could not load live trades" error={open.error} onRetry={() => void open.refetch()} />}
    {open.isLoading && <Skeleton lines={5} height={260} />}
    {open.isSuccess && <>
      <TerminalPanel id="intelligence-live-list" title="Open trades">
        <DataTable rows={rows} columns={columns} getRowKey={(row) => row.id} selectedRowKey={activeId} onRowSelect={(row) => setSelectedId(row.id)} caption="Open trades" emptyTitle="No open trades" emptyDescription="Trades appear here while a strategy holds a position." />
      </TerminalPanel>
      {activeId !== null && <LiveDetail key={activeId} episodeId={activeId} />}
    </>}
  </>
}
