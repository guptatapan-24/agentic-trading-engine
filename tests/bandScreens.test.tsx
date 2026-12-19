import {render, screen, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import type {UseQueryResult} from '@tanstack/react-query'

import chartJson from './fixtures/band_api/chart.json'
import detailJson from './fixtures/band_api/detail.json'
import ledgerJson from './fixtures/band_api/ledger.json'
import pnlJson from './fixtures/band_api/pnl.json'

import type {StrategyChartData, StrategyInstance, StrategyLedgerRow, StrategyPnl, StrategyTimelineItem} from '../src/api/types'
import {StrategyLedgerGrid} from '../src/features/strategies/StrategyLedger'
import {RunningPnlStrip, StrategyPnlPanel, pnlCurve} from '../src/features/strategies/StrategyPerformance'
import {plotTime, priceTraces} from '../src/features/strategies/strategyPriceChart'
import {bandGateReasons, bandPositionText, exitSummary, positionTagLabel, workflowStage} from '../src/features/strategies/bandView'
import {StateBadge, WorkflowStage} from '../src/features/strategies/StrategyBadges'

// Ledger rows as the Phase 2-8 backend sends them (apps/strategies/reporting.py `_run_row`). The three bands are the
// 14-17 Dec 2026 ones from the report; the figures are the report's, not invented.
const BAND_17 = '20261217:25417.16:313.39'
const BAND_15 = '20261215:25885.85:244.80'

function row(overrides: Partial<StrategyLedgerRow>): StrategyLedgerRow {
  return {
    id: 'run:1', run_id: 1, time: '2026-12-17T04:30:00Z', evaluated_at: '2026-12-17T04:30:03Z',
    bar_close: '25652.2', spot: '25652.2', decision: 'NO_TRADE', signal_type: 'NO_ACTION', status: 'NO_ELIGIBLE_STRUCTURE',
    gate: 'IV / POP / EV / TQS', rps: '59.65', rps_threshold: '60', rps_passed: false,
    iv_score: 34.7, iv_score_threshold: '27', iv_passed: true, iv_rank: 31, iv_percentile: 40,
    tqs: '58', tqs_threshold: '60', tqs_passed: false,
    atr_support: 25417.16, atr_resistance: 25887.24, oi_support: null, oi_resistance: null,
    selected_strategy: null, candidates: [], orders: [], target_count: 0,
    reason: 'No structure passed the entry gate', reason_details: [],
    band_id: BAND_17, band_stale: false, prior_close_source: 'DAILY_BAR', position_in_band: 0.5, to_support: 235, to_resistance: 235,
    entry_band: null, exit_audit: null, exit_reason_codes: null,
    ...overrides,
  } as StrategyLedgerRow
}

function renderGrid(rows: StrategyLedgerRow[]) {
  return render(<MemoryRouter><StrategyLedgerGrid rows={rows} /></MemoryRouter>)
}

const rowsOf = () => within(screen.getByRole('grid', {name: 'Strategy decision ledger'})).getAllByRole('row').slice(1)

describe('activity log: position in the band', () => {
  test('shows p and the distances instead of the inside/outside flag', () => {
    renderGrid([row({position_in_band: 0.22, to_support: 105, to_resistance: 365, spot: '25522.16'})])
    const cell = rowsOf()[0]
    expect(cell).toHaveTextContent('p = 0.22 (105 to support, 365 to resistance)')
    expect(cell).not.toHaveTextContent('spot inside band')
  })

  test('a row from before the band record keeps the old flag, and no p is invented', () => {
    renderGrid([row({band_id: null, position_in_band: null, to_support: null, to_resistance: null, band_stale: null, prior_close_source: null})])
    expect(rowsOf()[0]).toHaveTextContent('spot inside band')
    expect(rowsOf()[0]).not.toHaveTextContent('p =')
  })

  test('a spot outside the band shows a p below 0 or above 1 with a negative distance', () => {
    expect(bandPositionText(row({position_in_band: -0.08, to_support: -37.5, to_resistance: 507.5}))).toBe('p = -0.08 (-38 to support, 508 to resistance)')
    expect(bandPositionText(row({position_in_band: null, atr_support: null, atr_resistance: null}))).toBeNull()
  })

  test('hold and exit rows show the entry band and today’s band, the band id on hover, and a stale mark', () => {
    renderGrid([row({
      id: 'run:7', decision: 'HOLDING', band_stale: true, prior_close_source: 'OFFICIAL_CLOSE',
      entry_band: {band_id: BAND_15, support: 25645.53, resistance: 26126.17},
    })])
    const cell = rowsOf()[0]
    expect(cell).toHaveTextContent('entry band 25,646 – 26,126')
    expect(cell).toHaveTextContent('stale')
    expect(cell).toHaveTextContent('official close')
    expect(cell.querySelector(`[title*="${BAND_17}"]`)).not.toBeNull()
    expect(cell.querySelector(`[title*="${BAND_15}"]`)).not.toBeNull()
  })

  test('a row that is not managing a trade has no entry band line', () => {
    renderGrid([row({})])
    expect(rowsOf()[0]).not.toHaveTextContent('entry band')
  })
})

describe('activity log: band gate reasons on blocked candidates', () => {
  test('parses the reasons from the candidate’s rejection text', () => {
    expect(bandGateReasons('BAND_GATE: OFF_CENTRE, NO_PUT_WALL_AT_SUPPORT')).toEqual(['OFF_CENTRE', 'NO_PUT_WALL_AT_SUPPORT'])
    expect(bandGateReasons('minimum POP not met')).toBeNull()
    expect(bandGateReasons(null)).toBeNull()
  })

  test('the drawer lists each band gate reason in words', async () => {
    const user = userEvent.setup()
    renderGrid([row({
      candidates: [
        {strategy_key: 'IRON_CONDOR', eligible: false, rejection_reason: 'BAND_GATE: OFF_CENTRE, BAND_STALE', tqs: 58, pop: 0.47},
        {strategy_key: 'PUT_CREDIT_SPREAD', eligible: false, rejection_reason: 'minimum POP not met'},
      ],
    })])
    await user.click(within(rowsOf()[0]).getByText('No structure passed the entry gate'))
    const drawer = screen.getByRole('dialog')
    expect(drawer).toHaveTextContent('Band gate')
    expect(drawer).toHaveTextContent('Spot is not near the middle of the band')
    expect(drawer).toHaveTextContent('Band is stale')
    expect(drawer).toHaveTextContent('minimum POP not met')
    expect(drawer).toHaveTextContent(BAND_17)
  })
})

describe('exit rows: trigger levels and the exit audit', () => {
  const exited = row({
    id: 'run:9', decision: 'EXITED', signal_type: 'EXIT_OPTIONS', status: 'EXIT_GATE_EXIT', reason: 'Exit: hard stop',
    entry_band: {band_id: BAND_15, support: 25645.53, resistance: 26126.17},
    exit_reason_codes: ['HARD_STOP_LOSS'],
    exit_audit: {mark_loss: 5.35, fill_loss: 4.55, fill_vs_mark: -0.8, booked_rs: -2960.32, units: 65, fees_rs: 143.2, fill_debit: 44.9, cost_to_close_mid: 45.7, entry_credit: 40.35},
    hold: {source: 'EXIT_GATE', action: 'EXIT', reason: 'HARD_STOP_LOSS', profile: 'DEFAULT', cost_to_close_mid: 45.7, cost_to_close_exec: 46.75, entry_credit: 40.35, max_loss: 9.65,
      stop_cost_to_close: 45.18, lower_trigger: 25590.0, upper_trigger: 26130.0, band_check_ran: 1, bar_close: 25652.2, marks_valid: 1},
    orders: [],
  })

  test('the grid row carries the reason code and the audit in one line', () => {
    renderGrid([exited])
    const cell = rowsOf()[0]
    expect(cell).toHaveTextContent('HARD_STOP_LOSS')
    expect(cell).toHaveTextContent('mark loss 5.35')
    expect(cell).toHaveTextContent('fill loss 4.55')
  })

  test('the drawer shows the trigger levels and every audit figure', async () => {
    const user = userEvent.setup()
    renderGrid([exited])
    await user.click(within(rowsOf()[0]).getByText('Exit: hard stop'))
    const drawer = screen.getByRole('dialog')
    expect(drawer).toHaveTextContent('Exit audit')
    expect(drawer).toHaveTextContent('Mark loss (mid)5.35 pts')
    expect(drawer).toHaveTextContent('Fill loss4.55 pts')
    expect(drawer).toHaveTextContent('Fill vs mark-0.80 pts')
    expect(drawer).toHaveTextContent('Booked after exit charges₹-2,960.32')
    expect(drawer).toHaveTextContent('Band-break triggers')
    expect(drawer).toHaveTextContent('below 25,590.00')
    expect(drawer).toHaveTextContent('above 26,130.00')
    expect(drawer).toHaveTextContent('15-minute close checked: yes')
    expect(drawer).toHaveTextContent('Marks valid')
  })

  test('an audit the backend could not compute says why and shows no figure', async () => {
    const user = userEvent.setup()
    renderGrid([{...exited, exit_audit: {unavailable: 'exit legs do not pair up (1 buys, 2 sells)'}, hold: {...exited.hold!, lower_trigger: undefined, upper_trigger: undefined, band_check_ran: undefined}}])
    expect(rowsOf()[0]).not.toHaveTextContent('mark loss')
    await user.click(within(rowsOf()[0]).getByText('Exit: hard stop'))
    const drawer = screen.getByRole('dialog')
    expect(drawer).toHaveTextContent('Exit audit unavailable: exit legs do not pair up (1 buys, 2 sells)')
    expect(drawer).not.toHaveTextContent('Band-break triggers')
  })

  test('a bar that was not a 15-minute close says the band check did not run', async () => {
    const user = userEvent.setup()
    renderGrid([{...exited, decision: 'HOLDING', exit_audit: null, exit_reason_codes: null, hold: {...exited.hold!, action: 'HOLD', band_check_ran: 0}}])
    await user.click(within(rowsOf()[0]).getByText('Exit: hard stop'))
    expect(screen.getByRole('dialog')).toHaveTextContent('15-minute close checked: no (not a 15-minute close)')
  })
})

describe('chart: the band per session and every marker with its reason', () => {
  const bar = (time: string, close: number) => ({time, open: close, high: close + 5, low: close - 5, close, volume: 1, version: 1})
  const times = ['2026-12-14T04:00:00Z', '2026-12-15T04:00:00Z', '2026-12-16T04:00:00Z', '2026-12-17T04:00:00Z', '2026-12-17T04:30:00Z']

  function chart(overrides: Partial<StrategyChartData> = {}): StrategyChartData {
    return {
      bars: times.map((time, index) => bar(time, 25600 + index * 20)), indicators: [], markers: [], source: 'x',
      atr_bands: [
        {time: times[0], support: '25697.37', resistance: '26186.52', band_id: '20261211:25942.00:326.00', stale: false},
        {time: times[1], support: '25645.53', resistance: '26126.17', band_id: BAND_15, stale: false},
        {time: times[2], support: '25645.53', resistance: '26126.17', band_id: BAND_15, stale: true},
        {time: times[3], support: '25417.16', resistance: '25887.24', band_id: BAND_17, stale: false},
        {time: times[4], support: '25417.16', resistance: '25887.24', band_id: BAND_17, stale: false},
      ],
      trade_markers: [], ...overrides,
    } as StrategyChartData
  }
  const byName = (traces: ReturnType<typeof priceTraces>) => Object.fromEntries(traces.map((trace) => [trace.name, trace])) as Record<string, Record<string, unknown>>

  test('a stale band is drawn dashed, and only the stale stretch', () => {
    const traces = byName(priceTraces(chart(), []))
    expect(traces['ATR support (stale band)'].line).toMatchObject({dash: 'dash'})
    expect((traces['ATR support (stale band)'].y as (number | null)[]).filter((value) => value !== null)).toContain(25645.53)
    // The solid line does not also draw the stale stretch.
    expect((traces['ATR support'].y as (number | null)[])[2]).toBeNull()
    expect((traces['ATR support'].y as (number | null)[])[3]).toBe(25417.16)
    expect(traces['ATR support'].text).toBeDefined()
  })

  test('with no stale band there is no stale trace and the solid line is unchanged', () => {
    const fresh = chart({atr_bands: chart().atr_bands!.map((item) => ({...item, stale: false}))})
    const traces = byName(priceTraces(fresh, []))
    expect(traces['ATR support (stale band)']).toBeUndefined()
    expect(traces['ATR support'].y).toEqual([25697.37, 25645.53, 25645.53, 25417.16, 25417.16])
  })

  test('bands from the older backend (no stale flag) draw as before', () => {
    const old = chart({atr_bands: chart().atr_bands!.map(({time, support, resistance}) => ({time, support, resistance}))})
    const traces = byName(priceTraces(old, []))
    expect(traces['ATR support (stale band)']).toBeUndefined()
    expect(traces['ATR support'].y).toHaveLength(5)
  })

  test('three entries and two exits give five markers, each with its reason code and band id', () => {
    const order = (side: string, symbol: string) => ({id: `${side}${symbol}`, symbol, side, quantity: 65, filled_quantity: 65, average_fill_price: 40, status: 'FILLED'})
    const marker = (type: 'ENTRY' | 'EXIT', time: string, rowId: string, code: string, extra = {}) => ({
      type, status: 'FILLED' as const, time, label: type === 'ENTRY' ? 'Entry · 7 fills' : 'Exit · 1 fill',
      reason_code: code, reason_codes: [code], band_id: BAND_17, entry_band_id: type === 'EXIT' ? BAND_15 : null, ledger_row_id: rowId, ...extra,
    })
    const rows = [
      row({id: 'run:1', time: times[0], decision: 'ENTERED', selected_strategy: 'IRON_CONDOR', spot: 25600, orders: [order('SELL', 'A'), order('BUY', 'B')]}),
      row({id: 'run:2', time: times[1], decision: 'EXITED', orders: [order('BUY', 'A'), order('SELL', 'B')]}),
      row({id: 'run:3', time: times[2], decision: 'ENTERED', selected_strategy: 'IRON_CONDOR', spot: 25640, orders: [order('SELL', 'A'), order('BUY', 'B')]}),
      row({id: 'run:4', time: times[3], decision: 'EXITED', exit_reason_codes: ['HARD_STOP_LOSS'], orders: [order('BUY', 'A'), order('SELL', 'B')]}),
      row({id: 'run:5', time: times[4], decision: 'ENTERED', selected_strategy: 'IRON_CONDOR', spot: 25660, orders: [order('SELL', 'A'), order('BUY', 'B')]}),
    ]
    const data = chart({trade_markers: [
      marker('ENTRY', '2026-12-14T04:02:00Z', 'run:1', 'IRON_CONDOR'),
      marker('EXIT', '2026-12-15T04:02:00Z', 'run:2', 'EXPIRY_DAY_TIME_EXIT'),
      marker('ENTRY', '2026-12-16T04:02:00Z', 'run:3', 'IRON_CONDOR'),
      marker('EXIT', '2026-12-17T04:31:14Z', 'run:4', 'HARD_STOP_LOSS'),
      marker('ENTRY', '2026-12-17T04:36:22Z', 'run:5', 'IRON_CONDOR'),
    ]})
    const traces = byName(priceTraces(data, rows))
    expect((traces['Entry fill'].x as string[]).length).toBe(3)
    expect((traces['Exit fill'].x as string[]).length).toBe(2)
    const exitText = (traces['Exit fill'].text as string[]).join('|')
    expect(exitText).toContain('HARD_STOP_LOSS')
    expect(exitText).toContain('EXPIRY_DAY_TIME_EXIT')
    expect(exitText).toContain(BAND_17)
    expect(exitText).toContain(`entry band ${BAND_15}`)
    expect((traces['Entry fill'].text as string[])[0]).toContain('IRON_CONDOR')
    // On the bar of the deciding row, not on the fill's wall-clock time.
    expect(traces['Exit fill'].x).toEqual([plotTime(times[1]), plotTime(times[3])])
    expect(traces['Entry fill'].x).toEqual([plotTime(times[0]), plotTime(times[2]), plotTime(times[4])])
  })

  test('a marker the ledger window no longer holds is still drawn, with no reason invented', () => {
    const data = chart({trade_markers: [{type: 'ENTRY', status: 'FILLED', time: '2026-12-15T04:02:00Z', label: 'Entry · 4 fills',
      reason_code: null, reason_codes: [], band_id: null, entry_band_id: null, ledger_row_id: null}]})
    const traces = byName(priceTraces(data, []))
    expect((traces['Entry fill'].x as string[]).length).toBe(1)
    expect((traces['Entry fill'].text as string[])[0]).toContain('reason not recorded')
  })
})

describe('P&L: marks badge and one figure', () => {
  function pnl(overrides: Partial<StrategyPnl> = {}): StrategyPnl {
    return {
      currency: 'INR', running_pnl: '1469.37', realized_pnl: '1576.62', gross_realized_pnl: '1800', unrealized_pnl: '-107.25', commissions: '223.38',
      open_position: true, marks_complete: true, marks_fresh: true, marks_valid: true, fill_count: 0, legs: [], series: [], as_of: '2026-12-19T06:00:00Z', scope: 'x',
      ...overrides,
    } as StrategyPnl
  }
  const query = (data: StrategyPnl) => ({isLoading: false, isError: false, data} as unknown as UseQueryResult<StrategyPnl, Error>)

  test.each([
    [{marks_valid: true, marks_fresh: true}, 'MARKS VALID'],
    [{marks_valid: false, marks_fresh: true}, 'MARKS INVALID'],
    [{marks_valid: true, marks_fresh: false}, 'MARKS NOT FRESH'],
    [{marks_valid: null, marks_fresh: true}, 'MARKS NOT CHECKED'],
  ])('badge for %j is %s', (overrides, label) => {
    render(<MemoryRouter><StrategyPnlPanel query={query(pnl(overrides))} /></MemoryRouter>)
    expect(screen.getByText(label)).toBeInTheDocument()
    expect(screen.queryByText('MARKS FRESH')).toBeNull()
  })

  test('the older backend (no marks_valid field) keeps its badge', () => {
    const {marks_valid: _omit, ...legacy} = pnl()
    render(<MemoryRouter><StrategyPnlPanel query={query(legacy as StrategyPnl)} /></MemoryRouter>)
    expect(screen.getByText('MARKS FRESH')).toBeInTheDocument()
  })

  test('a flat strategy shows no marks badge', () => {
    render(<MemoryRouter><StrategyPnlPanel query={query(pnl({open_position: false}))} /></MemoryRouter>)
    expect(screen.queryByText(/^MARKS/)).toBeNull()
  })

  test('header strip, headline card and the last point of the curve are the same running figure', () => {
    const data = pnl({fill_count: 3, series: [
      {time: '2026-12-17T04:36:00Z', realized: '1576.62', unrealized: '0', total: '1576.62', mark_basis: 'LAST_FILL'},
    ]})
    const {container} = render(<MemoryRouter><RunningPnlStrip query={query(data)} /><StrategyPnlPanel query={query(data)} /></MemoryRouter>)
    expect(container.querySelector('.running-pnl-strip strong')).toHaveTextContent('+₹1,469.37')
    expect(container.querySelector('.pnl-card-primary strong')).toHaveTextContent('+₹1,469.37')
    expect(pnlCurve(data)[0].data.at(-1)?.value).toBe(1469.37)
  })
})

describe('header tag and workflow card', () => {
  test('an option structure is tagged by what it is', () => {
    expect(positionTagLabel({kind: 'MULTI_LEG', structure: 'IRON_CONDOR', label: 'Iron Condor', legs: 4})).toBe('Iron Condor · 4 legs')
    expect(positionTagLabel(null)).toBeNull()
    expect(positionTagLabel(undefined)).toBeNull()
  })

  const workflow = (overrides = {}) => ({trace_id: 't', status: 'COMPLETED', active: false, terminal: true, current_stage: 'FILL_PROGRESS', poll_after_ms: 0, observed_at: 'x', ...overrides})
  const timeline: StrategyTimelineItem[] = [
    {stage: 'ORDER_SUBMITTED', status: 'COMPLETED'},
    {stage: 'FILL_PROGRESS', status: 'COMPLETED', label: 'Partially filled or filled'},
  ]

  test('a finished workflow names its last stage with that stage’s own status', () => {
    expect(workflowStage(workflow(), timeline)).toEqual({label: 'Final stage', value: 'FILL PROGRESS', status: 'COMPLETED'})
  })

  test('with no timeline entry for the stage the card says it is the last stage reached, with no status', () => {
    expect(workflowStage(workflow(), [])).toEqual({label: 'Final stage', value: 'FILL PROGRESS', status: null})
  })

  test('a running workflow keeps the plain current stage', () => {
    expect(workflowStage(workflow({status: 'ACTIVE', terminal: false, active: true}), timeline)).toEqual({label: 'Current stage', value: 'FILL PROGRESS', status: null})
    expect(workflowStage(undefined, [])).toEqual({label: 'Current stage', value: 'Created', status: null})
  })
})

describe('header tag and workflow card, as rendered', () => {
  const tag = {kind: 'MULTI_LEG' as const, structure: 'IRON_CONDOR', label: 'Iron Condor', legs: 4}

  test('a held condor reads as the condor, not LONG', () => {
    render(<StateBadge strategy={{state: 'LONG', position_tag: tag}} />)
    expect(screen.getByText('Iron Condor · 4 legs')).toBeInTheDocument()
    expect(screen.queryByText('LONG')).toBeNull()
  })

  test('a paused strategy still shows PAUSED, with the structure beside it', () => {
    render(<StateBadge strategy={{state: 'PAUSED', position_tag: tag}} />)
    expect(screen.getByText('PAUSED')).toBeInTheDocument()
    expect(screen.getByText('Iron Condor · 4 legs')).toBeInTheDocument()
  })

  test('a stock strategy, or an older backend, keeps the state badge', () => {
    render(<><StateBadge strategy={{state: 'LONG', position_tag: null}} /><StateBadge strategy={{state: 'FLAT'}} /></>)
    expect(screen.getByText('LONG')).toBeInTheDocument()
    expect(screen.getByText('FLAT')).toBeInTheDocument()
  })

  test('the workflow card calls a finished workflow’s stage the final stage, with its own status', () => {
    const {container} = render(<WorkflowStage workflow={{trace_id: 't', status: 'COMPLETED', active: false, terminal: true, current_stage: 'FILL_PROGRESS', poll_after_ms: 0, observed_at: 'x'}} timeline={[{stage: 'FILL_PROGRESS', status: 'COMPLETED'}]} />)
    expect(container).toHaveTextContent('Final stage')
    expect(container).toHaveTextContent('FILL PROGRESS')
    expect(container).toHaveTextContent('Completed'.toUpperCase())
    expect(container).not.toHaveTextContent('Current stage')
  })
})

// Compile-time shape check: the new fields are part of the API types.
const _instance: Pick<StrategyInstance, 'position_tag'> = {position_tag: {kind: 'MULTI_LEG', structure: 'IRON_CONDOR', label: 'Iron Condor', legs: 4}}
void _instance

const band = {ledger: ledgerJson, chart: chartJson, pnl: pnlJson, detail: detailJson}

// The backend's own output (see tests/fixtures/band_api/README.md) through the real components.
describe('contract: the Phase 2-8 backend response through the screens', () => {
  const ledger = band.ledger as unknown as StrategyLedgerRow[]
  const chartData = band.chart as unknown as StrategyChartData
  const exitRow = ledger.find((item) => item.decision === 'EXITED')!

  test('the stop exit shows its reason code, the audit, the entry band and p', async () => {
    const user = userEvent.setup()
    renderGrid(ledger)
    const exited = rowsOf().find((item) => item.textContent?.includes('Trade exited'))!
    expect(exited).toHaveTextContent('HARD_STOP_LOSS')
    expect(exited).toHaveTextContent('entry band 21,700 – 22,300')
    expect(exited).toHaveTextContent(/p = 0\.43 \(288 to support, 388 to resistance\)/)
    await user.click(within(exited).getByText(exitRow.reason))
    const drawer = screen.getByRole('dialog')
    expect(drawer).toHaveTextContent('Exit audit')
    expect(drawer).toHaveTextContent('Band-break triggers')
    expect(drawer).toHaveTextContent('below 21,650.00')
  })

  test('the hold row shows that the band check did not run on a bar that is not a 15-minute close', async () => {
    const user = userEvent.setup()
    renderGrid(ledger)
    const holding = rowsOf().find((item) => item.textContent?.includes('Holding'))!
    await user.click(within(holding).getAllByText(/Holding/)[0])
    expect(screen.getByRole('dialog')).toHaveTextContent('15-minute close checked: no (not a 15-minute close)')
    expect(screen.getByRole('dialog')).toHaveTextContent('Profit if closed at bid/ask, after charges₹120.5')
  })

  test('the chart marker carries the backend’s reason and band, placed on its deciding row', () => {
    const traces = Object.fromEntries(priceTraces(chartData, ledger).map((trace) => [trace.name, trace])) as Record<string, Record<string, unknown>>
    const entry = (traces['Entry fill'].text as string[])[0]
    expect(entry).toContain('IRON_CONDOR')
    expect(entry).toContain('band 20260904:22000.00:400.00')
    expect(traces['ATR support'].y).toEqual([21700, 21812.5])
    expect(traces['ATR support (stale band)']).toBeUndefined()
  })

  test('an open structure the backend could not check is not called valid, and a paused condor keeps both tags', () => {
    const pnl = band.pnl as unknown as StrategyPnl
    expect(pnl.marks_valid).toBeNull()
    render(<MemoryRouter><StrategyPnlPanel query={{isLoading: false, isError: false, data: pnl} as unknown as UseQueryResult<StrategyPnl, Error>} /></MemoryRouter>)
    expect(screen.getByText('MARKS NOT CHECKED')).toBeInTheDocument()
    render(<StateBadge strategy={band.detail as unknown as StrategyInstance} />)
    expect(screen.getByText('EXIT PENDING')).toBeInTheDocument()
    expect(screen.getByText('Iron Condor · 4 legs')).toBeInTheDocument()
  })
})

test('the exit line does not repeat a reason code the row’s own text already says', () => {
  expect(exitSummary({reason: 'HARD_STOP_LOSS', exit_reason_codes: ['HARD_STOP_LOSS'], exit_audit: null})).toBeNull()
  expect(exitSummary({reason: 'Exit: hard stop', exit_reason_codes: ['HARD_STOP_LOSS'], exit_audit: null})).toBe('HARD_STOP_LOSS')
})
