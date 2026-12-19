import {useMemo, useState} from 'react'
import Chip from '@mui/material/Chip'
import ToggleButton from '@mui/material/ToggleButton'
import ToggleButtonGroup from '@mui/material/ToggleButtonGroup'
import {DataGrid, type GridColDef} from '@mui/x-data-grid'
import type {UseQueryResult} from '@tanstack/react-query'
import type {DecimalValue, StrategyLedgerDecision, StrategyLedgerHold, StrategyLedgerRow, StrategyLedgerSelector} from '../../api/types'
import {PRIOR_CLOSE_SOURCE_LABELS, bandGateReasonText, bandGateReasons, bandPositionText, exitSummary, isAuditFigures} from './bandView'
import {DataTable, DetailDrawer, EmptyState, ErrorState, Skeleton, StatusBadge, TerminalPanel, formatDateTime, formatNumber, formatPercent} from '../../components/ui'
import {TerminalMuiProvider, terminalGridSx} from '../../components/ui/muiTheme'

type ChipColor = 'success' | 'error' | 'warning' | 'info' | 'default'

export const DECISION_LABELS: Record<StrategyLedgerDecision, {label: string; color: ChipColor}> = {
  ENTERED: {label: 'Trade entered', color: 'success'},
  EXITED: {label: 'Trade exited', color: 'error'},
  HOLDING: {label: 'Holding', color: 'info'},
  ORDERS_WORKING: {label: 'Orders working', color: 'info'},
  TARGET_SET: {label: 'Target set', color: 'info'},
  NO_TRADE: {label: 'No trade', color: 'default'},
  AWAITING_QUOTES: {label: 'Awaiting quotes', color: 'warning'},
  NOT_EVALUATED: {label: 'Not evaluated', color: 'warning'},
  ERROR: {label: 'Error', color: 'warning'},
}

const TRADE_DECISIONS = new Set<StrategyLedgerDecision>(['ENTERED', 'EXITED', 'TARGET_SET'])
const PROBLEM_DECISIONS = new Set<StrategyLedgerDecision>(['ERROR', 'NOT_EVALUATED', 'AWAITING_QUOTES'])
type LedgerFilter = 'all' | 'trades' | 'no-trade' | 'problems'

function numeric(value: DecimalValue | null | undefined) {
  if (value === null || value === undefined || value === '') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

export function DecisionChip({decision}: {decision: StrategyLedgerDecision}) {
  const config = DECISION_LABELS[decision] || {label: decision, color: 'default' as const}
  return <Chip size="small" label={config.label} color={config.color} variant={config.color === 'default' ? 'outlined' : 'filled'} sx={{fontWeight: 650, fontSize: 12}} />
}

/** A score against its floor: green when it cleared, red when it did not. On a holding or exit row the score is
 * the entry's (`entry`): shown greyed and labelled, not coloured as a new decision, with the live value below. */
export function ScoreCell({value, threshold, passed, entry = false, now}: {value: DecimalValue | null; threshold: DecimalValue | null; passed: boolean | null; entry?: boolean; now?: string | null}) {
  if (numeric(value) === null) return now ? <span className="ledger-score"><span className="ledger-muted">—</span><small className="ledger-now">{now}</small></span> : <span className="ledger-muted">—</span>
  const tone = entry ? 'ledger-entry' : passed === true ? 'ledger-pass' : passed === false ? 'ledger-fail' : ''
  return <span className="ledger-score">
    <strong className={`mono ${tone}`}>{formatNumber(value, 2)}</strong>
    {entry ? <small>at entry</small> : numeric(threshold) !== null && <small>{passed ? '≥' : '<'} {formatNumber(threshold, 2)}</small>}
    {now && <small className="ledger-now">{now}</small>}
  </span>
}

/** A price level with both decimals, so 25,590 and 25,590.00 are not confused with a rounded figure. */
const fixed2 = (value: number) => new Intl.NumberFormat(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(value)

function pct(value: number | null | undefined, digits = 0) {
  return value === null || value === undefined ? '—' : `${(value * 100).toFixed(digits)}%`
}

/** The live value shown under an entry score on holding rows. */
function liveRps(row: StrategyLedgerRow) {
  const rps = row.hold?.live?.rps
  return rps === null || rps === undefined ? null : `now ${formatNumber(rps, 2)}`
}

function liveIv(row: StrategyLedgerRow) {
  const live = row.hold?.live
  if (live?.short_iv_now != null) return `short IV ${pct(live.short_iv_now, 1)}${live.short_iv_entry != null ? ` (entry ${pct(live.short_iv_entry, 1)})` : ''}`
  if (row.selector?.iv_rv != null) return `IV/RV ${formatNumber(row.selector.iv_rv, 2)}`
  return null
}

function selectorBreach(row: StrategyLedgerRow) {
  const selector = row.selector
  if (!selector || (selector.breach_put == null && selector.breach_call == null)) return null
  return `breach P ${pct(selector.breach_put)} · C ${pct(selector.breach_call)}`
}

const compactTime = new Intl.DateTimeFormat(undefined, {day: '2-digit', month: 'short', year: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false})

export function formatBarTime(value: string | null) {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : compactTime.format(date)
}

function bandPosition(row: StrategyLedgerRow) {
  const spot = numeric(row.spot), support = numeric(row.atr_support), resistance = numeric(row.atr_resistance)
  if (spot === null || support === null || resistance === null) return null
  if (spot > resistance) return 'above band'
  if (spot < support) return 'below band'
  return 'inside band'
}

/** Today's band, where the spot sits in it, the band the trade was opened in (hold and exit rows), and whether the
 * band is stale. The band ids are on hover. Rows from before the band record show the old inside/outside flag. */
function BandCell({row}: {row: StrategyLedgerRow}) {
  const position = bandPositionText(row)
  const legacy = bandPosition(row)
  const source = row.prior_close_source ? PRIOR_CLOSE_SOURCE_LABELS[row.prior_close_source] || row.prior_close_source : null
  return <span className="ledger-score">
    <span className="mono" title={row.band_id ? `Band ${row.band_id}` : undefined}>{formatNumber(row.atr_support, 0)} – {formatNumber(row.atr_resistance, 0)}</span>
    {position ? <small>{position}</small> : legacy && <small>spot {legacy}</small>}
    {row.entry_band && <small className="mono" title={`Entry band ${row.entry_band.band_id}`}>entry band {formatNumber(row.entry_band.support, 0)} – {formatNumber(row.entry_band.resistance, 0)}</small>}
    {(row.band_stale || source) && <small>{row.band_stale && <span className="ledger-warn" title="The daily input of this band is not the previous trading day's">stale </span>}{source && `centre: ${source}`}</small>}
  </span>
}

function orderSummary(row: StrategyLedgerRow) {
  if (!row.orders.length) return TRADE_DECISIONS.has(row.decision) ? 'No order yet' : '—'
  const counts = new Map<string, number>()
  row.orders.forEach((order) => counts.set(order.status, (counts.get(order.status) || 0) + 1))
  return [...counts.entries()].map(([status, count]) => `${count} ${status.replaceAll('_', ' ').toLowerCase()}`).join(' · ')
}

export function filterLedger(rows: StrategyLedgerRow[], filter: LedgerFilter) {
  if (filter === 'trades') return rows.filter((row) => TRADE_DECISIONS.has(row.decision))
  if (filter === 'no-trade') return rows.filter((row) => row.decision === 'NO_TRADE')
  if (filter === 'problems') return rows.filter((row) => PROBLEM_DECISIONS.has(row.decision))
  return rows
}

const columns: GridColDef<StrategyLedgerRow>[] = [
  {
    field: 'time', headerName: 'Bar', width: 142, type: 'dateTime',
    valueGetter: (value) => (value ? new Date(value as string) : null),
    renderCell: ({row}) => <span className="mono ledger-time">{formatBarTime(row.time)}</span>,
  },
  {
    field: 'decision', headerName: 'Decision', width: 165, type: 'singleSelect',
    valueOptions: Object.entries(DECISION_LABELS).map(([value, item]) => ({value, label: item.label})),
    renderCell: ({row}) => <span className="ledger-score">
      <DecisionChip decision={row.decision} />
      {row.selected_strategy ? <small>{row.selected_strategy.replaceAll('_', ' ')}</small>
        : row.gate && !TRADE_DECISIONS.has(row.decision) ? <small>stopped at {row.gate}</small> : null}
    </span>,
  },
  {
    field: 'rps', headerName: 'RPS', width: 86, type: 'number', headerAlign: 'left', align: 'left',
    valueGetter: (value) => numeric(value as DecimalValue),
    renderCell: ({row}) => <ScoreCell value={row.rps} threshold={row.rps_threshold} passed={row.rps_passed} entry={row.values_basis === 'ENTRY'} now={liveRps(row)} />,
  },
  {
    field: 'iv_score', headerName: 'IV score', width: 86, type: 'number', headerAlign: 'left', align: 'left',
    valueGetter: (value) => numeric(value as DecimalValue),
    renderCell: ({row}) => <ScoreCell value={row.iv_score} threshold={row.iv_score_threshold} passed={row.iv_passed} entry={row.values_basis === 'ENTRY'} now={liveIv(row)} />,
  },
  {
    field: 'tqs', headerName: 'TQS', width: 86, type: 'number', headerAlign: 'left', align: 'left',
    valueGetter: (value) => numeric(value as DecimalValue),
    renderCell: ({row}) => <ScoreCell value={row.tqs} threshold={row.tqs_threshold} passed={row.tqs_passed} entry={row.values_basis === 'ENTRY'} now={selectorBreach(row)} />,
  },
  {
    field: 'spot', headerName: 'Spot', width: 92, type: 'number', headerAlign: 'left', align: 'left',
    valueGetter: (value, row) => numeric((value as DecimalValue) ?? row.bar_close),
    renderCell: ({row}) => <span className="mono">{formatNumber(row.spot ?? row.bar_close, 2)}</span>,
  },
  {
    field: 'atr_band', headerName: 'ATR band', width: 232, sortable: false,
    valueGetter: (_value, row) => (numeric(row.atr_support) === null ? '' : `${row.atr_support} – ${row.atr_resistance}`),
    renderCell: ({row}) => numeric(row.atr_support) === null ? <span className="ledger-muted">—</span> : <BandCell row={row} />,
  },
  {
    field: 'reason', headerName: 'Why', flex: 1, minWidth: 300, sortable: false,
    renderCell: ({row}) => <div className="ledger-reason">
      <span>{row.reason}</span>
      {exitSummary(row) && <small className="ledger-exit">{exitSummary(row)}</small>}
      {row.reason_details.slice(0, 2).map((detail) => <small key={detail}>{detail}</small>)}
      {row.reason_details.length > 2 && <small className="ledger-more">+{row.reason_details.length - 2} more — open row for all</small>}
    </div>,
  },
  {
    field: 'orders', headerName: 'Orders', width: 118, sortable: false,
    valueGetter: (_value, row) => orderSummary(row),
    renderCell: ({value}) => <small className="ledger-orders">{value as string}</small>,
  },
]

function LedgerSummary({rows}: {rows: StrategyLedgerRow[]}) {
  const count = (decision: StrategyLedgerDecision) => rows.filter((row) => row.decision === decision).length
  return <div className="ledger-summary" aria-label="Ledger summary">
    <span><strong>{rows.length}</strong> bars</span>
    <span className="ledger-pass"><strong>{count('ENTERED')}</strong> entries</span>
    <span className="ledger-fail"><strong>{count('EXITED')}</strong> exits</span>
    <span><strong>{count('NO_TRADE')}</strong> no trade</span>
    {rows.some((row) => PROBLEM_DECISIONS.has(row.decision)) && <span className="ledger-warn"><strong>{rows.filter((row) => PROBLEM_DECISIONS.has(row.decision)).length}</strong> not evaluated / errors</span>}
  </div>
}

export function StrategyLedgerGrid({rows, pageSize = 25}: {rows: StrategyLedgerRow[]; pageSize?: number}) {
  const [filter, setFilter] = useState<LedgerFilter>('all')
  const [selected, setSelected] = useState<StrategyLedgerRow | null>(null)
  const visible = useMemo(() => filterLedger(rows, filter), [rows, filter])
  return <TerminalMuiProvider>
    <div className="ledger-toolbar">
      <LedgerSummary rows={rows} />
      <ToggleButtonGroup size="small" exclusive value={filter} onChange={(_event, value: LedgerFilter | null) => value && setFilter(value)} aria-label="Filter ledger rows">
        <ToggleButton value="all">All bars</ToggleButton>
        <ToggleButton value="trades">Trades</ToggleButton>
        <ToggleButton value="no-trade">No trade</ToggleButton>
        <ToggleButton value="problems">Errors</ToggleButton>
      </ToggleButtonGroup>
    </div>
    <DataGrid
      rows={visible}
      columns={columns}
      density="compact"
      autoHeight
      getRowHeight={() => 'auto'}
      disableVirtualization
      disableRowSelectionOnClick
      showToolbar
      label="Strategy decision ledger"
      slotProps={{toolbar: {showQuickFilter: true, csvOptions: {fileName: 'strategy-ledger'}, printOptions: {disableToolbarButton: true}}}}
      initialState={{
        sorting: {sortModel: [{field: 'time', sort: 'desc'}]},
        pagination: {paginationModel: {pageSize}},
      }}
      pageSizeOptions={[10, 25, 50, 100]}
      getRowClassName={({row}) => row.decision === 'ENTERED' ? 'grid-row-entered' : row.decision === 'EXITED' ? 'grid-row-exited' : PROBLEM_DECISIONS.has(row.decision) ? 'grid-row-error' : ''}
      onRowClick={({row}) => setSelected(row)}
      localeText={{noRowsLabel: filter === 'all' ? 'No evaluated bars yet' : 'No bars match this filter'}}
      sx={terminalGridSx}
    />
    <LedgerRowDrawer row={selected} onClose={() => setSelected(null)} />
  </TerminalMuiProvider>
}

function LedgerRowDrawer({row, onClose}: {row: StrategyLedgerRow | null; onClose: () => void}) {
  if (!row) return null
  return <DetailDrawer open title={DECISION_LABELS[row.decision]?.label || row.decision} subtitle={`Bar ${formatDateTime(row.time)}${row.run_id ? ` · run ${row.run_id}` : ''}`} onClose={onClose}>
    <section className="ledger-drawer-reason">
      <DecisionChip decision={row.decision} />
      <p>{row.reason}</p>
      {row.exit_reason_codes && row.exit_reason_codes.length > 0 && <p className="ledger-codes">Exit reason: {row.exit_reason_codes.map((code) => <code key={code}>{code}</code>)}</p>}
      {row.reason_details.length > 0 && <ul>{row.reason_details.map((detail) => <li key={detail}>{detail}</li>)}</ul>}
    </section>
    <dl className="detail-list columns">
      <div><dt>RPS</dt><dd><ScoreCell value={row.rps} threshold={row.rps_threshold} passed={row.rps_passed} entry={row.values_basis === 'ENTRY'} now={liveRps(row)} /></dd></div>
      <div><dt>IV score</dt><dd><ScoreCell value={row.iv_score} threshold={row.iv_score_threshold} passed={row.iv_passed} entry={row.values_basis === 'ENTRY'} now={liveIv(row)} /></dd></div>
      <div><dt>TQS</dt><dd><ScoreCell value={row.tqs} threshold={row.tqs_threshold} passed={row.tqs_passed} entry={row.values_basis === 'ENTRY'} /></dd></div>
      <div><dt>IV rank / percentile</dt><dd className="mono">{formatNumber(row.iv_rank, 2)} / {formatNumber(row.iv_percentile, 2)}</dd></div>
      <div><dt>Spot</dt><dd className="mono">{formatNumber(row.spot ?? row.bar_close, 2)}</dd></div>
      <div><dt>ATR band</dt><dd className="mono">{formatNumber(row.atr_support, 2)} – {formatNumber(row.atr_resistance, 2)}</dd></div>
      {bandPositionText(row) && <div><dt>Position in band</dt><dd className="mono">{bandPositionText(row)}</dd></div>}
      {row.band_id && <div><dt>Band</dt><dd className="mono">{row.band_id}{row.band_stale && <small className="ledger-warn"> stale</small>}{row.prior_close_source && <small> centre: {PRIOR_CLOSE_SOURCE_LABELS[row.prior_close_source] || row.prior_close_source}</small>}</dd></div>}
      {row.entry_band && <div><dt>Entry band</dt><dd className="mono">{formatNumber(row.entry_band.support, 2)} – {formatNumber(row.entry_band.resistance, 2)}<small> {row.entry_band.band_id}</small></dd></div>}
      <div><dt>OI walls</dt><dd className="mono">{formatNumber(row.oi_support, 2)} – {formatNumber(row.oi_resistance, 2)}</dd></div>
      <div><dt>Gate status</dt><dd><StatusBadge status={row.status || 'UNKNOWN'} /></dd></div>
    </dl>
    {row.hold && <LiveExitCheck hold={row.hold} exited={row.decision === 'EXITED'} entryRps={row.rps} />}
    {row.decision === 'EXITED' && row.exit_audit && <ExitAudit audit={row.exit_audit} />}
    {row.selector && <SelectorMeasures selector={row.selector} />}
    {row.candidates.length > 0 && <>
      <h4 className="ledger-drawer-heading">Candidate structures</h4>
      <DataTable
        rows={row.candidates}
        getRowKey={(item) => item.strategy_key || JSON.stringify(item)}
        columns={[
          {id: 'key', header: 'Structure', cell: (item) => <strong>{item.strategy_key?.replaceAll('_', ' ') || '—'}</strong>},
          {id: 'outcome', header: 'Outcome', cell: (item) => <StatusBadge status={item.eligible ? 'ELIGIBLE' : 'REFUSED'} />},
          {id: 'iv', header: 'IV score', align: 'right', cell: (item) => formatNumber(item.iv_score, 2)},
          {id: 'tqs', header: 'TQS', align: 'right', cell: (item) => formatNumber(item.tqs, 2)},
          {id: 'pop', header: 'POP', align: 'right', cell: (item) => item.pop == null ? '—' : formatPercent(item.pop)},
          {id: 'ev', header: 'Expected P&L', align: 'right', cell: (item) => formatNumber(item.expected_pnl, 2)},
          {id: 'reason', header: 'Reason', cell: (item) => <CandidateReason reason={item.rejection_reason} bandId={row.band_id} />},
        ]}
      />
    </>}
    {row.orders.length > 0 && <>
      <h4 className="ledger-drawer-heading">Orders placed</h4>
      <DataTable
        rows={row.orders}
        getRowKey={(order) => order.id}
        columns={[
          {id: 'symbol', header: 'Contract', cell: (order) => <strong>{order.symbol}</strong>},
          {id: 'side', header: 'Side', cell: (order) => <StatusBadge status={order.side} />},
          {id: 'qty', header: 'Filled / qty', align: 'right', cell: (order) => <span className="mono">{formatNumber(order.filled_quantity)} / {formatNumber(order.quantity)}</span>},
          {id: 'price', header: 'Avg fill', align: 'right', cell: (order) => <span className="mono">{formatNumber(order.average_fill_price, 2)}</span>},
          {id: 'status', header: 'Status', cell: (order) => <StatusBadge status={order.status} />},
        ]}
      />
    </>}
  </DetailDrawer>
}

/** The open trade on this bar, from the exit check itself; never filled in when the check could not run. */
export function LiveExitCheck({hold, exited, entryRps}: {hold: StrategyLedgerHold; exited: boolean; entryRps: DecimalValue | null}) {
  const live = hold.live
  const heading = exited ? 'At exit' : 'Live exit check'
  if (hold.unavailable) return <section aria-label={heading}>
    <h4 className="ledger-drawer-heading">{heading}</h4>
    <p className="field-help">Live hold values unavailable: {hold.unavailable}</p>
  </section>
  const gate = hold.source === 'EXIT_GATE'
  return <section aria-label={heading}>
    <h4 className="ledger-drawer-heading">{heading}{gate && hold.profile ? ` · ${hold.profile} profile` : ''}</h4>
    <dl className="detail-list columns">
      <div><dt>Action</dt><dd><StatusBadge status={hold.action || 'UNKNOWN'} />{hold.reason && hold.reason !== hold.action && <small> {hold.reason.replaceAll('_', ' ').toLowerCase()}</small>}</dd></div>
      {gate ? <>
        <div><dt>Credit captured</dt><dd className="mono">{pct(hold.capture)} <small>peak {pct(hold.peak_capture)}</small></dd></div>
        <div><dt>Cost to close (mid / exec)</dt><dd className="mono">{formatNumber(hold.cost_to_close_mid ?? null, 2)} / {formatNumber(hold.cost_to_close_exec ?? null, 2)}</dd></div>
        <div><dt>Hard stop at cost to close</dt><dd className="mono">{formatNumber(hold.stop_cost_to_close ?? null, 2)}</dd></div>
        <div><dt>Profit if closed now</dt><dd className="mono">₹{formatNumber(hold.locked_profit_after_close_rs ?? null, 2)}</dd></div>
        <div><dt>Entry credit / max loss (pts)</dt><dd className="mono">{formatNumber(hold.entry_credit ?? null, 2)} / {formatNumber(hold.max_loss ?? null, 2)}</dd></div>
        {hold.locked_profit_exec_rs != null && <div><dt>Profit if closed at bid/ask, after charges</dt><dd className="mono">₹{formatNumber(hold.locked_profit_exec_rs, 2)}</dd></div>}
        <div><dt>Trading days to expiry</dt><dd className="mono">{formatNumber(hold.trading_days_to_expiry ?? null, 2)}</dd></div>
        {(hold.lower_trigger != null || hold.upper_trigger != null) && <div><dt>Band-break triggers</dt><dd className="mono">
          {hold.lower_trigger != null && `below ${fixed2(hold.lower_trigger)}`}{hold.lower_trigger != null && hold.upper_trigger != null && ' · '}{hold.upper_trigger != null && `above ${fixed2(hold.upper_trigger)}`}
          {hold.bar_close != null && <small> bar close {fixed2(hold.bar_close)}</small>}
          {hold.band_check_ran != null && <small> 15-minute close checked: {hold.band_check_ran ? 'yes' : 'no (not a 15-minute close)'}</small>}
        </dd></div>}
        {hold.marks_valid != null && <div><dt>Marks valid</dt><dd>{hold.marks_valid ? 'yes' : <span className="ledger-fail">no: P&amp;L-based exits wait</span>}</dd></div>}
      </> : <>
        <div><dt>P&amp;L now / peak</dt><dd className="mono">{formatNumber(hold.current_pnl ?? null, 2)} / {formatNumber(hold.peak_pnl ?? null, 2)}</dd></div>
        <div><dt>Captured / given back</dt><dd className="mono">{pct(hold.profit_capture_pct)} / {pct(hold.profit_giveback_pct)}</dd></div>
        <div><dt>IV / volume change</dt><dd className="mono">{pct(hold.iv_change_pct)} / {pct(hold.volume_change_pct)}</dd></div>
        <div><dt>POP / P(loss)</dt><dd className="mono">{pct(hold.probability_of_profit)} / {pct(hold.probability_of_loss)}</dd></div>
        <div><dt>Expected P&amp;L if held</dt><dd className="mono">{formatNumber(hold.expected_pnl_if_hold ?? null, 2)}</dd></div>
        <div><dt>DTE</dt><dd className="mono">{hold.dte ?? '—'}</dd></div>
      </>}
      <div><dt>RPS now / at entry</dt><dd className="mono">{live?.rps != null ? formatNumber(live.rps, 2) : '—'} / {formatNumber(entryRps, 2)}{live?.rps_note && <small> {live.rps_note}</small>}{live?.rps_unavailable && <small> unavailable: {live.rps_unavailable}</small>}</dd></div>
      <div><dt>Short-leg IV now / at entry</dt><dd className="mono">{pct(live?.short_iv_now, 1)} / {pct(live?.short_iv_entry, 1)}</dd></div>
    </dl>
    {hold.quote_error && <p className="field-help">Quotes: {hold.quote_error}</p>}
  </section>
}

const points = (value: number) => `${value.toFixed(2)} pts`
const signedPoints = (value: number) => `${value > 0 ? '+' : ''}${value.toFixed(2)} pts`

/** The exit's mark against its fills (recorded by the backend; a figure it could not compute is not shown). */
export function ExitAudit({audit}: {audit: NonNullable<StrategyLedgerRow['exit_audit']>}) {
  if (!isAuditFigures(audit)) return <section aria-label="Exit audit">
    <h4 className="ledger-drawer-heading">Exit audit</h4>
    <p className="field-help">Exit audit unavailable: {audit.unavailable}</p>
  </section>
  return <section aria-label="Exit audit">
    <h4 className="ledger-drawer-heading">Exit audit</h4>
    <dl className="detail-list columns">
      <div><dt>Mark loss (mid)</dt><dd className="mono">{points(audit.mark_loss)}</dd></div>
      <div><dt>Fill loss</dt><dd className="mono">{points(audit.fill_loss)}</dd></div>
      <div><dt>Fill vs mark</dt><dd className="mono">{signedPoints(audit.fill_vs_mark)}</dd></div>
      <div><dt>Booked after exit charges</dt><dd className="mono">₹{formatNumber(audit.booked_rs, 2)}</dd></div>
      <div><dt>Exit fills</dt><dd className="mono">debit {audit.fill_debit.toFixed(2)} against {audit.cost_to_close_mid.toFixed(2)} at mid<small> credit {audit.entry_credit.toFixed(2)} · {audit.units} units · charges ₹{formatNumber(audit.fees_rs, 2)}</small></dd></div>
    </dl>
  </section>
}

/** A candidate's refusal. The band entry gate's reasons are listed one by one in words; anything else is the engine's own text. */
function CandidateReason({reason, bandId}: {reason?: string | null; bandId?: string | null}) {
  const band = bandGateReasons(reason)
  if (!band) return <small>{reason || '—'}</small>
  return <div className="ledger-band-gate">
    <small><strong>Band gate</strong>{bandId && <span className="mono" title="The band the gate used"> {bandId}</span>}</small>
    <ul>{band.map((item) => <li key={item}><small>{bandGateReasonText(item)}</small></li>)}</ul>
  </div>
}

/** The two-sided selector's own measures: it weighs IV against realised volatility and breach odds, not IV score / TQS. */
export function SelectorMeasures({selector}: {selector: StrategyLedgerSelector}) {
  return <section aria-label="Selector measures">
    <h4 className="ledger-drawer-heading">Two-sided selector</h4>
    <dl className="detail-list columns">
      <div><dt>Structure</dt><dd>{selector.structure?.replaceAll('_', ' ') || '—'}</dd></div>
      <div><dt>Expiry</dt><dd className="mono">{selector.expiry || '—'} <small>{formatNumber(selector.trading_days_to_expiry, 2)} trading days</small></dd></div>
      <div><dt>ATM IV / realised vol 10d</dt><dd className="mono">{pct(selector.iv_atm, 1)} / {pct(selector.realised_vol_10d, 1)}</dd></div>
      <div><dt>IV / RV</dt><dd className="mono">{formatNumber(selector.iv_rv, 2)}</dd></div>
      <div><dt>Breach put / call</dt><dd className="mono">{pct(selector.breach_put)} / {pct(selector.breach_call)}</dd></div>
      <div><dt>Est. credit / max loss</dt><dd className="mono">{formatNumber(selector.est_credit, 2)} / {formatNumber(selector.max_loss, 2)}</dd></div>
    </dl>
  </section>
}

export function StrategyLedgerPanel({query, pageSize, title = 'Decision ledger'}: {query: UseQueryResult<StrategyLedgerRow[], Error>; pageSize?: number; title?: string}) {
  const description = 'Every evaluated bar: RPS, IV score and TQS against their floors, the ATR band, and exactly why a trade was or was not placed. While a trade is open the scores are its entry values; the live exit check is shown beside them.'
  if (query.isLoading) return <TerminalPanel id="strategy-ledger" title={title} description={description}><Skeleton lines={6} /></TerminalPanel>
  if (query.isError) return <ErrorState title="Ledger is unavailable" error={query.error} onRetry={() => void query.refetch()} />
  const rows = Array.isArray(query.data) ? query.data : []
  return <TerminalPanel id="strategy-ledger" title={title} description={description} className="detail-wide">
    {rows.length ? <StrategyLedgerGrid rows={rows} pageSize={pageSize} /> : <EmptyState title="No evaluated bars yet" description="A ledger row is written for every final bar the strategy evaluates." />}
  </TerminalPanel>
}
