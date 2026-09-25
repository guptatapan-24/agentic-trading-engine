import {DataGrid, type GridColDef} from '@mui/x-data-grid'
import type {UseQueryResult} from '@tanstack/react-query'
import type {DecimalValue, StrategyChartData, StrategyPnl, StrategyPnlLeg, StrategyTradeMarker} from '../../api/types'
import {TerminalChart, type ChartLine, type ChartMarker} from '../../components/charts/TerminalChart'
import {EmptyState, ErrorState, Skeleton, StatusBadge, TerminalPanel, formatDateTime, formatMoney, formatNumber} from '../../components/ui'
import {TerminalMuiProvider, terminalGridSx} from '../../components/ui/muiTheme'

function signed(value: DecimalValue | undefined) {
  const number = Number(value ?? 0)
  return number > 0 ? 'positive' : number < 0 ? 'negative' : 'neutral'
}

function Money({value, currency}: {value: DecimalValue | undefined; currency: string}) {
  const number = Number(value ?? 0)
  return <span className={`pnl-${signed(value)}`}>{number > 0 ? '+' : ''}{formatMoney(value, currency)}</span>
}

function isPnl(value: unknown): value is StrategyPnl {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value) && 'running_pnl' in (value as object)
}

/** Always-visible headline: this strategy's running P&L, not the account's. */
export function RunningPnlStrip({query}: {query: UseQueryResult<StrategyPnl, Error>}) {
  if (query.isLoading) return <div className="running-pnl-strip" aria-busy="true"><span>Running P&L</span><strong>…</strong></div>
  if (query.isError || !isPnl(query.data)) return <div className="running-pnl-strip"><span>Running P&L</span><strong className="pnl-neutral">Unavailable</strong></div>
  const pnl = query.data
  return <div className="running-pnl-strip" aria-label="Strategy running P&L">
    <div><span>Running P&L</span><strong><Money value={pnl.running_pnl} currency={pnl.currency} /></strong></div>
    <div><span>Realized (net)</span><b><Money value={pnl.realized_pnl} currency={pnl.currency} /></b></div>
    <div><span>Unrealized</span><b><Money value={pnl.unrealized_pnl} currency={pnl.currency} /></b></div>
    <div><span>Position</span><b>{pnl.open_position ? 'Open' : 'Flat'}</b></div>
    <small>Strategy-attributed fills only · updated {formatDateTime(pnl.as_of)}</small>
  </div>
}

const legColumns = (currency: string): GridColDef<StrategyPnlLeg>[] => [
  {field: 'symbol', headerName: 'Leg', flex: 1, minWidth: 160, renderCell: ({row}) => <strong>{row.symbol}</strong>},
  {field: 'quantity', headerName: 'Qty', width: 80, type: 'number', valueGetter: (value) => Number(value), renderCell: ({row}) => <span className="mono">{formatNumber(row.quantity)}</span>},
  {field: 'average_price', headerName: 'Avg price', width: 105, type: 'number', valueGetter: (value) => Number(value), renderCell: ({row}) => <span className="mono">{row.open ? formatNumber(row.average_price, 2) : '—'}</span>},
  {field: 'mark_price', headerName: 'Mark', width: 150, type: 'number', valueGetter: (value) => (value == null ? null : Number(value)), renderCell: ({row}) => <span className="ledger-score"><span className="mono">{formatNumber(row.mark_price, 2)}</span>{row.open && <small>{row.mark_fresh ? 'fresh' : 'not fresh'} · {(row.mark_source || '—').replaceAll('_', ' ').toLowerCase()}</small>}</span>},
  {field: 'unrealized_pnl', headerName: 'Unrealized', width: 130, type: 'number', valueGetter: (value) => Number(value), renderCell: ({row}) => <Money value={row.unrealized_pnl} currency={currency} />},
  {field: 'realized_pnl', headerName: 'Realized (net)', width: 130, type: 'number', valueGetter: (value) => Number(value), renderCell: ({row}) => <Money value={row.realized_pnl} currency={currency} />},
]

export function StrategyPnlPanel({query}: {query: UseQueryResult<StrategyPnl, Error>}) {
  const description = 'Realized plus open mark-to-market on the quantity attributed to this strategy, net of its share of commissions'
  if (query.isLoading) return <TerminalPanel id="strategy-pnl" title="Running P&L" description={description} className="detail-wide"><Skeleton lines={3} /></TerminalPanel>
  if (query.isError) return <ErrorState title="Strategy P&L is unavailable" error={query.error} onRetry={() => void query.refetch()} />
  if (!isPnl(query.data)) return null
  const pnl = query.data
  const curve = pnlCurve(pnl)
  const markBadge = !pnl.open_position ? null : pnl.marks_complete && pnl.marks_fresh
    ? <StatusBadge status="MARKS FRESH" tone="positive" />
    : <StatusBadge status={pnl.marks_complete ? 'MARKS NOT FRESH' : 'MARKED AT LAST FILL'} tone="warning" />
  return <TerminalPanel id="strategy-pnl" title="Running P&L" description={description} className="detail-wide" badge={markBadge}>
    <div className="pnl-grid">
      <article className="pnl-card pnl-card-primary"><span>Running P&L</span><strong><Money value={pnl.running_pnl} currency={pnl.currency} /></strong><small>{pnl.open_position ? 'Position open' : 'Flat'} · {pnl.fill_count} fills</small></article>
      <article className="pnl-card"><span>Realized (net of fees)</span><strong><Money value={pnl.realized_pnl} currency={pnl.currency} /></strong><small>Gross {formatMoney(pnl.gross_realized_pnl, pnl.currency)}</small></article>
      <article className="pnl-card"><span>Unrealized</span><strong><Money value={pnl.unrealized_pnl} currency={pnl.currency} /></strong><small>Open legs marked to market</small></article>
      <article className="pnl-card"><span>Commissions</span><strong className="pnl-neutral">{formatMoney(pnl.commissions, pnl.currency)}</strong><small>This strategy's share</small></article>
    </div>
    {pnl.fill_count === 0 ? <EmptyState title="No fills yet" description="Running P&L starts with the first fill attributed to this strategy." /> : <>
      {curve.length > 0 && <TerminalChart id="strategy-pnl-curve" height={200} lines={curve} ariaLabel="Strategy running P&L over time" />}
      <TerminalMuiProvider>
        <DataGrid rows={pnl.legs} columns={legColumns(pnl.currency)} getRowId={(row) => row.instrument_id} density="compact" autoHeight hideFooter disableVirtualization disableRowSelectionOnClick label="Strategy legs P&L" sx={{...terminalGridSx, mt: 1.5}} />
      </TerminalMuiProvider>
    </>}
  </TerminalPanel>
}

/** The curve ends on the headline figure: the running P&L at `as_of`, on
 * current marks, so the chart and the cards never disagree. */
export function pnlCurve(pnl: StrategyPnl): ChartLine[] {
  const data = pnl.series.map((point) => ({time: point.time, value: Number(point.total)}))
  const last = data.at(-1)
  const asOf = new Date(pnl.as_of).getTime()
  if (last && Number.isFinite(asOf)) {
    const lastAt = new Date(last.time).getTime()
    const end = {time: new Date(Math.max(asOf, lastAt)).toISOString(), value: Number(pnl.running_pnl)}
    // The chart keys points by whole second; replace rather than duplicate.
    if (Math.floor(asOf / 1000) <= Math.floor(lastAt / 1000)) data[data.length - 1] = end
    else data.push(end)
  }
  return data.length > 1 ? [{name: 'Running P&L', type: 'area', data}] : []
}

/** Place a marker on the bar that contains it: bars are stamped with their
 * window end, so that is the first bar ending at or after the event. */
export function snapToBar(time: string, barTimes: number[]) {
  const target = new Date(time).getTime()
  if (!barTimes.length || !Number.isFinite(target)) return time
  const match = barTimes.find((barTime) => barTime >= target) ?? barTimes[barTimes.length - 1]
  return new Date(match).toISOString()
}

/** One marker per bar and kind: several entries or exits on the same bar
 * would otherwise stack into a column of labels that hides the candles. */
export function tradeMarkers(markers: StrategyTradeMarker[], barTimes: number[]): ChartMarker[] {
  const grouped = new Map<string, {marker: ChartMarker; count: number}>()
  markers.forEach((item) => {
    const time = snapToBar(item.time, barTimes)
    const kind = `${item.type === 'ENTRY' ? 'entry' : 'exit'}${item.status === 'PENDING' ? '-pending' : ''}` as ChartMarker['kind']
    const group = grouped.get(`${time}:${kind}`)
    if (!group) { grouped.set(`${time}:${kind}`, {marker: {time, kind, label: item.label}, count: 1}); return }
    group.count += 1
    group.marker.label = `${item.type === 'ENTRY' ? 'Entry' : 'Exit'} ×${group.count}`
  })
  return [...grouped.values()].map((group) => group.marker)
}

/** The frozen band is often wide of the day's price. Fit the price scale to
 * the candles and the edge nearest the latest close only, so a far edge does
 * not flatten the candles; it is still drawn when the view reaches it. */
export function atrLines(data: StrategyChartData, lastClose?: number): ChartLine[] {
  const bands = data.atr_bands || []
  if (!bands.length) return []
  const band = bands[bands.length - 1]
  const below = lastClose !== undefined && lastClose < Number(band.support)
  const above = lastClose !== undefined && lastClose > Number(band.resistance)
  return [
    {name: 'ATR resistance', color: '#ef5f67', dashed: true, step: true, autoscale: !below, data: bands.map((band) => ({time: band.time, value: Number(band.resistance)}))},
    {name: 'ATR support', color: '#28b781', dashed: true, step: true, autoscale: !above, data: bands.map((band) => ({time: band.time, value: Number(band.support)}))},
  ]
}

export function StrategyTradeChart({query}: {query: UseQueryResult<StrategyChartData, Error>}) {
  if (query.isLoading) return <TerminalPanel id="strategy-chart-loading" collapsible={false}><Skeleton height={420} /></TerminalPanel>
  if (query.isError || !query.data) return <ErrorState title="Strategy chart is unavailable" error={query.error} onRetry={() => void query.refetch()} />
  const data = query.data
  const bars = data.bars.map((bar) => ({time: bar.time, open: Number(bar.open), high: Number(bar.high), low: Number(bar.low), close: Number(bar.close), volume: Number(bar.volume)}))
  const barTimes = bars.map((bar) => new Date(bar.time).getTime()).filter(Number.isFinite).sort((left, right) => left - right)
  const markers = tradeMarkers(data.trade_markers || [], barTimes)
  const lastClose = bars.at(-1)?.close
  const lines = atrLines(data, lastClose)
  const band = data.atr_bands?.at(-1)
  const position = band && lastClose !== undefined
    ? lastClose > Number(band.resistance) ? 'above the band' : lastClose < Number(band.support) ? 'below the band' : 'inside the band'
    : null
  const entries = (data.trade_markers || []).filter((marker) => marker.type === 'ENTRY' && marker.status === 'FILLED').length
  const exits = (data.trade_markers || []).filter((marker) => marker.type === 'EXIT' && marker.status === 'FILLED').length
  return <TerminalPanel id="strategy-chart" title="Price, ATR boundary & trade points" description={`Source: ${data.source}. Only executed entries and exits are marked; the dashed lines are the frozen ATR boundary.`} className="detail-wide">
    <div className="trade-chart-legend">
      <span><i className="legend-arrow entry">▲</i>Entry ({entries})</span>
      <span><i className="legend-arrow exit">▼</i>Exit ({exits})</span>
      <span><i className="legend-dot pending" />Signal awaiting fill</span>
      <span><i className="legend-dash resistance" />ATR resistance</span>
      <span><i className="legend-dash support" />ATR support</span>
      {band ? <strong className="mono">Latest band {formatNumber(band.support, 2)} – {formatNumber(band.resistance, 2)}{position ? ` · close ${formatNumber(lastClose, 2)} ${position}` : ''}</strong> : <strong>No ATR boundary measured yet</strong>}
    </div>
    <TerminalChart id="strategy-price" height={460} defaultChartType="candlestick" candles={bars} lines={lines} markers={markers} ariaLabel="Strategy price chart with ATR boundary, entry and exit points" />
  </TerminalPanel>
}
