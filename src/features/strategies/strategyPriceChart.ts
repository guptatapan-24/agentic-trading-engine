import type {StrategyChartData, StrategyLedgerRow} from '../../api/types'
import type {PlotTrace} from '../../components/charts/PlotlyChart'
import {formatNumber, formatPercent} from '../../components/ui'

// Plotly trace builders for the strategy price chart, drawn the same way as the
// options-research backtest's "causal range audit": candles, the frozen daily
// ATR range as solid step lines, the OI walls, and trades as hover-only points.

export const MARKER_COLORS = {ENTRY: '#7fa58c', EXIT: '#a17176', PENDING: '#aa9b76'}

/** Plotly draws date strings as wall-clock time, so hand it the viewer's
 * local time rather than a UTC ISO string. */
export function plotTime(value: string) {
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return value
  const pad = (number: number) => String(number).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

const number = (value: unknown) => value === null || value === undefined || value === '' ? null : Number(value)

/** Place a point on the bar that contains it: bars are stamped with their
 * window end, so that is the first bar ending at or after the event. */
export function snapToBar(time: string, barTimes: number[]) {
  const target = new Date(time).getTime()
  if (!barTimes.length || !Number.isFinite(target)) return time
  const match = barTimes.find((barTime) => barTime >= target) ?? barTimes[barTimes.length - 1]
  return new Date(match).toISOString()
}

const filledOrders = (row: StrategyLedgerRow) => row.orders.filter((order) => Number(order.filled_quantity) > 0)
const orderLines = (row: StrategyLedgerRow) => filledOrders(row)
  .map((order) => `${order.side} ${formatNumber(order.filled_quantity)} ${order.symbol} @ ${formatNumber(order.average_fill_price, 2)}`)

function entryText(row: StrategyLedgerRow) {
  const chosen = row.candidates.find((item) => item.strategy_key === row.selected_strategy)
  return [
    row.selected_strategy?.replaceAll('_', ' ') || 'Entry',
    `RPS ${formatNumber(row.rps ?? undefined, 2)} · POP ${chosen?.pop == null ? '—' : formatPercent(chosen.pop)}`,
    `EV ${formatNumber(chosen?.expected_pnl ?? undefined, 2)} · max loss ${formatNumber(chosen?.max_loss ?? undefined, 2)}`,
    ...orderLines(row),
  ].join('<br>')
}

export function priceTraces(data: StrategyChartData, ledger: StrategyLedgerRow[] = []): PlotTrace[] {
  const bars = [...data.bars].sort((left, right) => Date.parse(left.time) - Date.parse(right.time))
  const barTimes = bars.map((bar) => Date.parse(bar.time))
  const closes = new Map(bars.map((bar) => [Date.parse(bar.time), Number(bar.close)]))
  const start = barTimes[0] ?? Number.NEGATIVE_INFINITY
  const rows = ledger.filter((row) => row.time && Date.parse(row.time) >= start)
    .sort((left, right) => Date.parse(left.time!) - Date.parse(right.time!))
  const bands = data.atr_bands || []
  // A decision sits on the candle it was made on, not on its own spot figure,
  // which is the frozen daily observation and would float off the candles.
  const at = (row: StrategyLedgerRow) => closes.get(Date.parse(row.time!)) ?? number(row.bar_close) ?? number(row.spot)

  // The ledger attaches every order to the decision that produced it, so a
  // trade is drawn on that decision's bar. Fill wall-clock times can lie past
  // the last candle (bars evaluated late), which would pile every trade onto it.
  const attributed = rows.some((row) => row.orders.length > 0)
  const entryRows = attributed
    ? rows.filter((row) => row.decision === 'ENTERED' && filledOrders(row).length > 0)
    // Without order attribution, a run of entry signals is one entry.
    : rows.filter((row, index) => row.decision === 'ENTERED' && rows[index - 1]?.decision !== 'ENTERED')
  const exitRows = rows.filter((row) => row.decision === 'EXITED' && (!attributed || filledOrders(row).length > 0))

  const trades = (attributed ? (data.trade_markers || []).filter((marker) => marker.status === 'PENDING') : data.trade_markers || []).map((marker) => {
    const time = snapToBar(marker.time, barTimes)
    return {...marker, x: plotTime(time), y: closes.get(Date.parse(time)) ?? null}
  })
  const tradeTrace = (name: string, color: string, items: {x: string; y: number | null; label: string}[]) => ({
    type: 'scatter', mode: 'markers', name,
    x: items.map((item) => item.x), y: items.map((item) => item.y), text: items.map((item) => item.label),
    marker: {size: 9, color},
    hovertemplate: '%{text}<br>%{x}<extra></extra>',
  })
  const exits = attributed
    ? exitRows.map((row) => ({x: plotTime(row.time!), y: at(row), label: ['Exit', row.reason, ...orderLines(row)].filter(Boolean).join('<br>')}))
    : trades.filter((item) => item.type === 'EXIT' && item.status === 'FILLED')

  return [
    {
      type: 'candlestick', name: 'Underlying OHLC',
      x: bars.map((bar) => plotTime(bar.time)),
      open: bars.map((bar) => Number(bar.open)), high: bars.map((bar) => Number(bar.high)),
      low: bars.map((bar) => Number(bar.low)), close: bars.map((bar) => Number(bar.close)),
      increasing: {line: {color: '#30d79b'}}, decreasing: {line: {color: '#d66b78'}},
    },
    {
      type: 'scatter', mode: 'lines', name: 'ATR support',
      x: bands.map((band) => plotTime(band.time)), y: bands.map((band) => number(band.support)),
      line: {color: '#30d79b', width: 2, shape: 'hv'}, connectgaps: false,
    },
    {
      type: 'scatter', mode: 'lines', name: 'ATR resistance',
      x: bands.map((band) => plotTime(band.time)), y: bands.map((band) => number(band.resistance)),
      line: {color: '#f6b84a', width: 2, shape: 'hv'}, connectgaps: false,
    },
    {
      type: 'scatter', mode: 'lines+markers', name: 'Put OI wall',
      x: rows.map((row) => plotTime(row.time!)), y: rows.map((row) => number(row.oi_support)),
      line: {color: '#56b9ff', width: 1, dash: 'dot'}, marker: {size: 4}, connectgaps: false,
    },
    {
      type: 'scatter', mode: 'lines+markers', name: 'Call OI wall',
      x: rows.map((row) => plotTime(row.time!)), y: rows.map((row) => number(row.oi_resistance)),
      line: {color: '#cc7dff', width: 1, dash: 'dot'}, marker: {size: 4}, connectgaps: false,
    },
    tradeTrace('Entry fill', MARKER_COLORS.ENTRY, attributed ? [] : trades.filter((item) => item.type === 'ENTRY' && item.status === 'FILLED')),
    tradeTrace('Exit fill', MARKER_COLORS.EXIT, exits),
    tradeTrace('Signal awaiting fill', MARKER_COLORS.PENDING, trades.filter((item) => item.status === 'PENDING')),
    // Last, so an entry is never hidden under a fill point on the same bar.
    {
      type: 'scatter', mode: 'markers', name: 'RPS + POP entry',
      x: entryRows.map((row) => plotTime(row.time!)), y: entryRows.map(at), text: entryRows.map(entryText),
      marker: {size: 12, color: '#f6b84a', symbol: 'triangle-up', line: {color: '#151d24', width: 1}},
      hovertemplate: '%{text}<br>%{x}<extra></extra>',
    },
    // A line with no values would only add an empty legend entry.
  ].filter((trace) => trace.type === 'candlestick' || (trace.y as (number | null)[]).some((value) => value !== null))
}
