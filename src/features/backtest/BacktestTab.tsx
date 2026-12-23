import {useMemo, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {ChevronDown, Play} from 'lucide-react'
import {useSearchParams} from 'react-router-dom'
import type {StrategyInstance} from '../../api/types'
import {EmptyState, ErrorState, Skeleton, StatusBadge, formatDateTime} from '../../components/ui'
import {backtestQueries, startBacktest} from './queries'
import type {BacktestCapital, BacktestEquityPoint, BacktestRun, BacktestTrade, BacktestTradeMargin, EntryWhy, ExitWhy, LiveComparison, NightlyCheck} from './types'
import './backtest.css'

const rupees = (value: string | number | null | undefined, signed = false) => {
  if (value === null || value === undefined || value === '') return '—'
  const number = Number(value)
  const text = new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR', maximumFractionDigits: 0}).format(Math.abs(number))
  return `${number < 0 ? '−' : signed && number > 0 ? '+' : ''}${text}`
}
const tone = (value: string | number | null | undefined) => (value === null || value === undefined || Number(value) === 0 ? '' : Number(value) > 0 ? 'bt-positive' : 'bt-negative')
// Margin moments are NSE times: always shown in IST, whatever the browser's zone.
const istMoment = (value?: string | null) => (value ? new Intl.DateTimeFormat('en-IN', {day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'Asia/Kolkata'}).format(new Date(value)) : '—')
const BINDING_REASONS: Record<string, string> = {
  'expiry-day open (ELM +2%)': 'expiry-day margin at the open',
  'EOD re-margin': 'end-of-day margin',
  'EOD flat': 'end of day, losses with no position open',
}
// The planner names the event that set the peak: an expiry-day open, an end-of-day re-margin, or an order ("SELL NIFTY ...").
const bindingReason = (reason?: string | null) => (!reason ? '' : BINDING_REASONS[reason] || `order ${reason}`)
const day = (value?: string | null) => (value ? new Intl.DateTimeFormat('en-IN', {day: 'numeric', month: 'short', year: 'numeric'}).format(new Date(value)) : '—')

const GATE_LABELS: Record<string, string> = {
  ENTER: 'Entered a trade',
  ENTRY_GATE_CLOSED: 'RPS score below the floor',
  NO_ELIGIBLE_STRUCTURE: 'No structure passed the gates',
  NO_LIQUID_STRUCTURE: 'Strikes too thin to trade',
  EXPIRY_ALREADY_ENTERED: 'Already traded this expiry',
  NO_EXPIRY: 'No expiry in the DTE window',
  ENTRY_WINDOW_CLOSED: 'Before the entry window',
  MISSING_BOUNDARY: 'Not enough history for RPS',
  NO_CHAIN: 'No option prices that minute',
  HOLD: 'Holding a position',
  EXIT: 'Exit decided',
  EXIT_PENDING: 'Exit in progress',
  ENTRY_PENDING: 'Entry waiting for the open',
}
const EXIT_LABELS: Record<string, string> = {
  EXPIRY_RULE: 'Expiry rule', HOLD_PERIOD: 'Hold period', SOFT_EXIT: 'Soft exit', EXPIRED_SETTLED: 'Settled at expiry',
  EXPIRY_DAY_TIME_EXIT: 'Expiry-day time exit', HARD_STOP: 'Hard stop', HARD_STOP_LOSS: 'Stop loss', PROFIT_TARGET: 'Profit target',
}
const label = (map: Record<string, string>, key: string) => map[key] || key.replaceAll('_', ' ').toLowerCase().replace(/^\w/, (c) => c.toUpperCase())

function isoDaysAgo(days: number) {
  const date = new Date()
  date.setDate(date.getDate() - days)
  return date.toISOString().slice(0, 10)
}

const isoDay = (value: string | null) => (value && /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : '')

export function BacktestTab({strategy}: {strategy: StrategyInstance}) {
  const defaults = useQuery(backtestQueries.defaults(strategy.id))
  const runs = useQuery(backtestQueries.runs(strategy.id))
  // A link can bring the dates of a new run (?from=&to=) or open one past run (?run=). The person still presses Run.
  const [searchParams] = useSearchParams()
  const from = isoDay(searchParams.get('from'))
  const to = isoDay(searchParams.get('to'))
  const linked = Number(searchParams.get('run')) || null
  const [picked, setPicked] = useState<{linked: number | null; id: number} | null>(null)
  const selected = picked && picked.linked === linked ? picked.id : linked
  const setSelected = (id: number) => setPicked({linked, id})
  const runId = selected ?? runs.data?.[0]?.id ?? null

  if (defaults.isLoading) return <Skeleton lines={6} height={360} />
  if (defaults.isError || !defaults.data) return <ErrorState title="Backtest is unavailable" error={defaults.error} onRetry={() => void defaults.refetch()} />
  if (!defaults.data.supported) {
    return <div className="bt-page"><section className="bt-card bt-quiet"><h2>Backtest</h2><p>Backtests replay option strategies on the stored option candles. This strategy trades a stock, so there is nothing to replay here yet.</p></section></div>
  }

  return <div className="bt-page">
    <RunForm key={`${from}|${to}`} strategy={strategy} onStarted={setSelected} suggestedFrom={from} suggestedTo={to} />
    <section className="bt-section">
      <header className="bt-section-head"><h2>Past runs</h2>{runs.data && runs.data.length > 0 && <span className="bt-muted">{runs.data.length} shown</span>}</header>
      {runs.isLoading ? <Skeleton lines={3} /> : runs.isError ? <ErrorState compact error={runs.error} /> :
        !runs.data?.length ? <p className="bt-muted">No backtests yet. Pick a date range above and run one.</p> :
        <ul className="bt-run-list">{runs.data.map((run) => <RunRow key={run.id} run={run} active={run.id === runId} onSelect={() => setSelected(run.id)} />)}</ul>}
    </section>
    {runId !== null && <RunDetail runId={runId} />}
    <NightlySection instanceId={strategy.id} />
  </div>
}

function RunForm({strategy, onStarted, suggestedFrom, suggestedTo}: {strategy: StrategyInstance; onStarted: (id: number) => void; suggestedFrom: string; suggestedTo: string}) {
  const queryClient = useQueryClient()
  const defaults = useQuery(backtestQueries.defaults(strategy.id)).data!
  const latest = defaults.history_to || isoDaysAgo(1)
  const earliest = defaults.history_from || isoDaysAgo(730)
  const threeMonthsBack = isoDaysAgo(91) > earliest ? isoDaysAgo(91) : earliest
  // Suggested dates outside our history are moved to its edge, never silently replaced by the default range.
  const within = (value: string) => (value < earliest ? earliest : value > latest ? latest : value)
  const [from, setFrom] = useState(suggestedFrom ? within(suggestedFrom) : threeMonthsBack)
  const [to, setTo] = useState(suggestedTo ? within(suggestedTo) : latest)
  const [capital, setCapital] = useState(String(Math.round(Number(defaults.default_capital) || 0) || ''))
  const [costs, setCosts] = useState('1')
  const start = useMutation({
    mutationFn: () => startBacktest(strategy.id, {date_from: from, date_to: to, starting_capital: capital || undefined, cost_multiplier: costs}),
    onSuccess: async (run) => {
      onStarted(run.id)
      await queryClient.invalidateQueries({queryKey: ['backtest', 'runs', strategy.id]})
    },
  })
  const presets: [string, number][] = [['1 month', 30], ['3 months', 91], ['6 months', 182], ['1 year', 365], ['2 years', 730]]

  return <section className="bt-card">
    <div className="bt-intro">
      <h2>Run a backtest</h2>
      <p>Replays <strong>{strategy.name}</strong> exactly as configured (version {defaults.version}, {defaults.timeframe} bars) over past sessions, with Zerodha charges on every order.</p>
      {defaults.history_available
        ? <p className="bt-muted">Market history available from {day(defaults.history_from)} to {day(defaults.history_to)}. It grows every night after the close.</p>
        : <p className="bt-muted">{defaults.history_error ? `Market history is unreachable: ${defaults.history_error}` : 'Market history is not configured on this server.'}</p>}
    </div>
    <div className="bt-presets" role="group" aria-label="Quick ranges">
      {presets.map(([name, days]) => <button key={name} type="button" className="bt-chip" onClick={() => { setTo(latest); setFrom(isoDaysAgo(days) > earliest ? isoDaysAgo(days) : earliest) }}>{name}</button>)}
    </div>
    <form className="bt-form" onSubmit={(event) => { event.preventDefault(); start.mutate() }}>
      <label><span>From</span><input type="date" value={from} min={earliest} max={to} onChange={(event) => setFrom(event.target.value)} required /></label>
      <label><span>To</span><input type="date" value={to} min={from} max={latest} onChange={(event) => setTo(event.target.value)} required /></label>
      <label><span>Starting capital (₹)</span><input type="number" inputMode="numeric" min={1000} step={1000} value={capital} onChange={(event) => setCapital(event.target.value)} /></label>
      <label><span>Charges</span><select value={costs} onChange={(event) => setCosts(event.target.value)}>
        <option value="1">Zerodha schedule</option><option value="1.5">1.5× (stress)</option><option value="2">2× (stress)</option><option value="0">None (gross only)</option>
      </select></label>
      <button className="button-primary bt-submit" type="submit" disabled={start.isPending || !defaults.history_available}><Play />{start.isPending ? 'Starting…' : 'Run backtest'}</button>
    </form>
    {start.isError && <ErrorState compact title="Could not start the backtest" error={start.error} />}
  </section>
}

function RunRow({run, active, onSelect}: {run: BacktestRun; active: boolean; onSelect: () => void}) {
  const running = run.status === 'QUEUED' || run.status === 'RUNNING'
  return <li><button type="button" className={`bt-run ${active ? 'active' : ''}`} onClick={onSelect} aria-pressed={active}>
    <span className="bt-run-dates">{day(run.date_from)} – {day(run.date_to)}</span>
    <span className="bt-run-meta">v{run.version_number} · {formatDateTime(run.created_at)}</span>
    <span className="bt-run-result">{running
      ? <span className="bt-progress" aria-label={`${run.progress}% done`}><span style={{width: `${Math.max(run.progress, 3)}%`}} /></span>
      : run.status === 'DONE'
        ? <><span className={tone(run.headline.net_pnl)}>{rupees(run.headline.net_pnl, true)}</span><span className="bt-muted">{run.headline.trades ?? 0} trades</span></>
        : <StatusBadge status={run.status} />}
    </span>
  </button></li>
}

type ResultView = 'overview' | 'trades' | 'checks'

function RunDetail({runId}: {runId: number}) {
  const run = useQuery(backtestQueries.run(runId))
  const done = run.data?.status === 'DONE'
  const trades = useQuery(backtestQueries.trades(runId, done))
  const equity = useQuery(backtestQueries.equity(runId, done))
  const [view, setView] = useState<ResultView>('overview')
  if (run.isLoading) return <Skeleton lines={5} height={300} />
  if (run.isError || !run.data) return <ErrorState error={run.error} />
  const item = run.data
  if (item.status === 'QUEUED' || item.status === 'RUNNING') {
    return <section className="bt-card bt-quiet"><h2>Running…</h2><p>{item.sessions_done} of {item.sessions_total || '…'} sessions replayed. You can leave this page; the run continues on the server.</p><div className="bt-progress bt-progress-wide"><span style={{width: `${Math.max(item.progress, 3)}%`}} /></div></section>
  }
  if (item.status === 'FAILED') return <section className="bt-card bt-quiet"><h2>This run failed</h2><p>{item.error || 'No reason was recorded.'}</p></section>
  const summary = item.summary || {}
  const count = summary.trades ?? 0
  const wins = summary.wins ?? 0
  const net = Number(summary.net_pnl ?? 0)
  const capital: BacktestCapital | undefined = summary.capital
  const tabs: [ResultView, string][] = [['overview', 'Overview'], ['trades', `Trades (${count})`], ['checks', 'Checks']]
  return <section className="bt-section">
    <header className="bt-section-head"><h2>Result</h2><span className="bt-muted">{day(item.date_from)} – {day(item.date_to)} · {summary.sessions_replayed ?? 0} sessions · version {item.version_number}</span></header>
    <div className="bt-card bt-headline">
      <p className="bt-headline-main">{net === 0 ? 'Broke even' : net > 0 ? 'Made ' : 'Lost '}{net !== 0 && <strong className={tone(net)}>{rupees(Math.abs(net))}</strong>} over {summary.sessions_replayed ?? 0} sessions.</p>
      <p className="bt-headline-sub">{count === 0 ? 'No trades: the entry gates never all passed. The Overview shows which gate stopped it.' : <>{count} {count === 1 ? 'trade' : 'trades'}, {wins} won and {count - wins} lost. Before charges the trades made <span className={tone(summary.gross_pnl)}>{rupees(summary.gross_pnl, true)}</span>; charges took {rupees(summary.charges)}.</>}</p>
      {capital && capital.sessions_short > 0 && <p className="bt-headline-sub bt-shortfall">Your {rupees(capital.starting_capital)} would have run short on {capital.sessions_short} of {summary.sessions_replayed ?? 0} sessions; the binding moment was {istMoment(capital.binding_at)}, {bindingReason(capital.binding_reason)}.</p>}
    </div>
    <div className={`bt-metrics ${capital ? 'bt-metrics-5' : ''}`}>
      <Metric label="Net P&L" value={rupees(summary.net_pnl, true)} className={tone(summary.net_pnl)} note={[
        summary.return_pct !== null && summary.return_pct !== undefined ? `${percent(summary.return_pct)} of ${rupees(item.starting_capital)}` : '',
        capital && capital.return_on_recommended_pct !== null ? `${percent(capital.return_on_recommended_pct)} of the capital needed` : '',
      ].filter(Boolean).join(' · ') || undefined} />
      {capital && <Metric label="Capital needed" value={rupees(capital.recommended_deposit)} title={`The deposit that covers every margin call in this run plus a 10% buffer. Model estimate, never enforced: no trade was skipped for margin.`}
        note={`needs ${rupees(capital.required_deposit)} at the peak, ${istMoment(capital.binding_at)}`} />}
      <Metric label="Trades won" value={`${wins} of ${count}`} note={summary.win_rate !== null && summary.win_rate !== undefined ? `${summary.win_rate}% win rate` : undefined} />
      <Metric label="Biggest drop" value={rupees(summary.max_drawdown)} note={summary.max_drawdown_pct ? `${summary.max_drawdown_pct}% below the peak` : undefined} />
      <Metric label="Charges" value={rupees(summary.charges)} note={`P&L before charges ${rupees(summary.gross_pnl, true)}`} />
    </div>
    <div className="bt-tabs" role="tablist">{tabs.map(([key, text]) => <button key={key} type="button" role="tab" aria-selected={view === key} className={view === key ? 'active' : ''} onClick={() => setView(key)}>{text}</button>)}</div>
    {view === 'overview' && <>
      <div className="bt-card bt-chart-card">
        <h3>Account value at the end of each session</h3>
        {equity.isLoading ? <Skeleton lines={4} height={220} /> : <EquityChart points={equity.data || []} start={Number(item.starting_capital)} />}
      </div>
      <Funnel funnel={summary.decision_funnel || {}} exits={summary.exit_reasons || {}} />
    </>}
    {view === 'trades' && <TradeList query={trades} />}
    {view === 'checks' && <>
      <LivePanel runId={runId} />
      <Assumptions run={item} />
    </>}
  </section>
}

const percent = (value: number) => `${value > 0 ? '+' : ''}${value}%`

function Metric({label: name, value, note, className = '', title}: {label: string; value: string; note?: string; className?: string; title?: string}) {
  return <div className="bt-metric" title={title}><span>{name}</span><strong className={className}>{value}</strong>{note && <small>{note}</small>}</div>
}

function EquityChart({points, start}: {points: BacktestEquityPoint[]; start: number}) {
  const [hover, setHover] = useState<number | null>(null)
  const geometry = useMemo(() => {
    if (!points.length) return null
    const values = points.map((point) => Number(point.equity))
    // Deposit needed per session (the session's highest), only when the run computed it.
    const deposits = points.some((point) => point.deposit_needed !== null && point.deposit_needed !== undefined)
      ? points.map((point) => Number(point.deposit_needed ?? 0)) : null
    const low = Math.min(start, ...values, ...(deposits || []))
    const high = Math.max(start, ...values, ...(deposits || []))
    const pad = (high - low || Math.abs(high) * 0.01 || 1) * 0.12
    const [w, h, left, right, top, bottom] = [760, 240, 8, 8, 12, 24]
    const x = (index: number) => left + (points.length === 1 ? (w - left - right) / 2 : (index / (points.length - 1)) * (w - left - right))
    const y = (value: number) => top + (1 - (value - (low - pad)) / (high - low + 2 * pad)) * (h - top - bottom)
    const path = values.map((value, index) => `${index ? 'L' : 'M'}${x(index).toFixed(1)},${y(value).toFixed(1)}`).join(' ')
    // A step per session: flat across the session, a vertical step half-way to the next one.
    const edge = (index: number) => (index <= 0 ? x(0) : index >= points.length ? x(points.length - 1) : (x(index - 1) + x(index)) / 2)
    const step = deposits && deposits.map((value, index) => `${index ? `V${y(value).toFixed(1)} ` : `M${edge(0).toFixed(1)},${y(value).toFixed(1)} `}H${edge(index + 1).toFixed(1)}`).join(' ')
    return {w, h, x, y, path, step, values, base: y(start), bottom}
  }, [points, start])
  if (!geometry) return <p className="bt-muted">No sessions were replayed in this range.</p>
  const {w, h, x, y, path, step, values, base, bottom} = geometry
  const index = hover
  const onMove = (event: React.PointerEvent<SVGSVGElement>) => {
    const box = event.currentTarget.getBoundingClientRect()
    const ratio = (event.clientX - box.left) / box.width
    setHover(Math.min(points.length - 1, Math.max(0, Math.round(ratio * (points.length - 1)))))
  }
  const last = values[values.length - 1]
  return <div className="bt-chart">
    {step && <p className="bt-legend"><span className="bt-legend-equity">Account value</span><span className="bt-legend-deposit">Deposit needed</span><span className="bt-muted">money the account had to start with to meet that session's margin after the losses so far (model estimate)</span></p>}
    <svg viewBox={`0 0 ${w} ${h}`} role="img" aria-label={`Equity from ${rupees(start)} to ${rupees(last)} over ${points.length} sessions`} onPointerMove={onMove} onPointerLeave={() => setHover(null)}>
      <line x1={0} x2={w} y1={base} y2={base} className="bt-chart-base" />
      {step && <path d={step} className="bt-chart-step" data-testid="bt-deposit-line" />}
      <path d={path} className="bt-chart-line" />
      <text x={w - 8} y={base - 6} textAnchor="end" className={`bt-chart-note ${step ? 'bt-chart-halo' : ''}`}>start {rupees(start)}</text>
      <text x={8} y={h - 6} className="bt-chart-note">{day(points[0].session_date)}</text>
      <text x={w - 8} y={h - 6} textAnchor="end" className="bt-chart-note">{day(points[points.length - 1].session_date)}</text>
      {index !== null && <>
        <line x1={x(index)} x2={x(index)} y1={0} y2={h - bottom} className="bt-chart-cross" />
        <circle cx={x(index)} cy={y(values[index])} r={4.5} className="bt-chart-dot" />
      </>}
    </svg>
    {index !== null && <div className="bt-tooltip" style={{left: `${(x(index) / w) * 100}%`}}>
      <strong>{rupees(points[index].equity)}</strong>
      <span>{day(points[index].session_date)}</span>
      <span>Realised {rupees(points[index].realised_net, true)}{Number(points[index].open_pnl) !== 0 ? ` · open ${rupees(points[index].open_pnl, true)}` : ''}</span>
      {step && <><span>Deposit needed {rupees(points[index].deposit_needed)}</span><span>Margin blocked {rupees(points[index].margin_blocked)}</span></>}
    </div>}
  </div>
}

function TradeList({query}: {query: {isLoading: boolean; isError: boolean; error: unknown; data?: BacktestTrade[]}}) {
  const [open, setOpen] = useState<number | null>(null)
  if (query.isLoading) return <Skeleton lines={4} />
  if (query.isError) return <ErrorState compact error={query.error} />
  const trades = query.data || []
  if (!trades.length) return <div className="bt-card"><EmptyState title="No trades in this range" description="The strategy's gates never all passed. The Overview shows which gate stopped it most." /></div>
  return <div className="bt-card bt-trades">
    <p className="bt-muted bt-hint">Click a trade to see its legs and why it opened and closed.</p>
    <table className="bt-table">
      <thead><tr><th>#</th><th>Trade</th><th>Opened</th><th>Closed</th><th>Closed because</th><th className="num">Margin at entry</th><th className="num">Net</th><th aria-label="Details" /></tr></thead>
      <tbody>{trades.map((trade) => <TradeRow key={trade.sequence} trade={trade} open={open === trade.sequence} onToggle={() => setOpen(open === trade.sequence ? null : trade.sequence)} />)}</tbody>
    </table>
  </div>
}

const strike = (value: string) => String(Number(value))
const shortTime = (value?: string | null) => (value ? new Intl.DateTimeFormat('en-IN', {day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit'}).format(new Date(value)) : '—')

function TradeRow({trade, open, onToggle}: {trade: BacktestTrade; open: boolean; onToggle: () => void}) {
  return <>
    <tr className={open ? 'open' : ''} onClick={onToggle}>
      <td className="bt-muted">{trade.sequence}</td>
      <td><span className="bt-cap">{trade.structure.replaceAll('_', ' ').toLowerCase()}</span><small className="bt-sub">expiry {day(trade.expiry)}</small></td>
      <td>{shortTime(trade.opened_at)}</td>
      <td>{shortTime(trade.closed_at)}</td>
      <td>{label(EXIT_LABELS, trade.exit_reason)}</td>
      <td className="num">{rupees(trade.margin?.blocked)}</td>
      <td className={`num bt-strong ${tone(trade.net_pnl)}`}>{rupees(trade.net_pnl, true)}</td>
      <td><button type="button" className="bt-icon" aria-expanded={open} aria-label="Show details"><ChevronDown /></button></td>
    </tr>
    {open && <tr className="bt-legs"><td colSpan={8}>
      <div className="bt-detail">
        <div className="bt-detail-block">
          <h4>The trade</h4>
          <table className="bt-mini">
            <thead><tr><th>Leg</th><th className="num">In</th><th className="num">Out</th></tr></thead>
            <tbody>{trade.legs.map((leg) => <tr key={`${leg.role}-${leg.strike}-${leg.right}`}>
              <td>{leg.side === 'BUY' ? 'Bought' : 'Sold'} {strike(leg.strike)} {leg.right === 'C' ? 'call' : 'put'}</td>
              <td className="num">{rupees(leg.entry_price)}</td>
              <td className="num">{rupees(leg.exit_price)}</td>
            </tr>)}</tbody>
          </table>
          <dl className="bt-facts">
            <Fact name="Credit received" value={rupees(trade.entry_credit)} />
            <Fact name="P&L before charges" value={rupees(trade.gross_pnl, true)} />
            <Fact name="Charges" value={rupees(trade.charges)} />
            <Fact name="Net" value={rupees(trade.net_pnl, true)} />
          </dl>
        </div>
        <MarginFacts margin={trade.margin} />
        <EntryReasons why={trade.entry.why} score={trade.entry.entry_score} />
        <ExitReasons exit={trade.exit} fallback={trade.entry.exit_detail} reason={trade.exit_reason} />
      </div>
    </td></tr>}
  </>
}

const num = (value: unknown, digits = 1) => (value === null || value === undefined || value === '' || Number.isNaN(Number(value)) ? null : Number(value).toLocaleString('en-IN', {maximumFractionDigits: digits}))

function Fact({name, value}: {name: string; value: string | null | undefined}) {
  if (value === null || value === undefined || value === '—') return null
  return <div className="bt-fact"><dt>{name}</dt><dd>{value}</dd></div>
}

function MarginFacts({margin}: {margin?: BacktestTradeMargin}) {
  if (!margin || margin.blocked === undefined) return null
  return <div className="bt-detail-block">
    <h4>Margin</h4>
    <dl className="bt-facts">
      <Fact name="Blocked at entry" value={rupees(margin.blocked)} />
      <Fact name="SPAN" value={rupees(margin.span)} />
      <Fact name="Exposure" value={rupees(margin.exposure)} />
      <Fact name="Cash to enter (hedge first)" value={rupees(margin.entry_cash_hedge_first)} />
      <Fact name="Extra on expiry day" value={rupees(margin.expiry_day_addon)} />
      <Fact name="Peak while open" value={rupees(margin.peak_blocked_while_open)} />
      <Fact name="Peak at" value={margin.peak_at ? istMoment(margin.peak_at) : null} />
    </dl>
  </div>
}

function EntryReasons({why, score}: {why?: EntryWhy; score?: string}) {
  const w = why || {}
  const band = (low?: unknown, high?: unknown) => (num(low, 0) && num(high, 0) ? `${num(low, 0)} – ${num(high, 0)}` : null)
  return <div className="bt-detail-block">
    <h4>Why it opened</h4>
    <dl className="bt-facts">
      <Fact name="RPS score" value={num(w.rps_score ?? score)} />
      <Fact name="NIFTY at entry" value={num(w.spot, 2)} />
      <Fact name="Expected range (ATR)" value={band(w.atr_support, w.atr_resistance)} />
      <Fact name="Chance of profit" value={w.pop_percent !== undefined ? `${num(w.pop_percent)}%` : null} />
      <Fact name="Trade quality (TQS)" value={num(w.tqs)} />
      <Fact name="Decision band" value={w.decision_band ? w.decision_band.replaceAll('_', ' ').toLowerCase() : null} />
      <Fact name="Most it could make" value={w.max_profit !== undefined ? rupees(w.max_profit) : null} />
      <Fact name="Most it could lose" value={w.max_loss !== undefined ? rupees(w.max_loss) : null} />
      <Fact name="Breakevens" value={band(w.breakeven_lower, w.breakeven_upper)} />
      <Fact name="Expected P&L after costs" value={w.net_expected_pnl !== undefined ? rupees(w.net_expected_pnl, true) : null} />
    </dl>
    {!why && <p className="bt-muted">Rerun this backtest to see the full entry reasons; older runs stored only the RPS score.</p>}
  </div>
}

function exitSentence(code: string, detail?: string) {
  const stop = detail?.match(/loss ([\d.]+) pts >= ([\d.]+) \((\d+)% of max loss ([\d.]+)\)/)
  if (stop) return `The loss reached ${Number(stop[1])} points, past the stop at ${Number(stop[2])} points (${stop[3]}% of the ${Number(stop[4])}-point maximum loss).`
  if (code === 'EXPIRY_DAY_TIME_EXIT') return 'Closed on expiry day at the set exit time, before the market closes.'
  return detail ? detail.replace(/^[A-Z_]+:\s*/, '') : ''
}

function ExitReasons({exit, fallback, reason}: {exit?: ExitWhy; fallback?: string; reason: string}) {
  const e = exit || {}
  const code = e.code || reason
  return <div className="bt-detail-block">
    <h4>Why it closed</h4>
    <p className="bt-reason"><strong>{label(EXIT_LABELS, code)}.</strong> {exitSentence(code, e.detail || fallback)}</p>
    <dl className="bt-facts">
      <Fact name="Decided at" value={e.decided_at ? shortTime(e.decided_at) : null} />
      <Fact name="NIFTY then" value={num(e.spot, 2)} />
      <Fact name="Cost to close at the stop" value={num(e.stop_cost_to_close, 2)} />
      <Fact name="Days to expiry" value={e.days_to_expiry !== undefined ? String(e.days_to_expiry) : null} />
      <Fact name="Days held" value={e.days_held !== undefined ? String(e.days_held) : null} />
    </dl>
  </div>
}

function LivePanel({runId}: {runId: number}) {
  const live = useQuery(backtestQueries.liveComparison(runId, true))
  if (live.isLoading) return <Skeleton lines={3} height={120} />
  if (live.isError || !live.data) return <div className="bt-card"><h3>Compared with live trading</h3><ErrorState error={live.error} /></div>
  const data: LiveComparison = live.data
  return <div className="bt-card">
    <h3>Compared with live trading</h3>
    {!data.live_entries ? <p className="bt-muted">This strategy placed no live or paper entries in these dates, so there is nothing to compare yet. Once it trades, its real fills appear here next to the replay.</p> : <>
      <div className="bt-metrics">
        <Metric label="Live entries" value={String(data.live_entries)} note={`${data.live_closed} closed`} />
        <Metric label="Live net P&L" value={rupees(data.live_net_pnl, true)} className={tone(data.live_net_pnl)} note={`charges ${rupees(data.live_charges)}`} />
        <Metric label="Backtest net P&L" value={rupees(data.backtest_net_pnl, true)} className={tone(data.backtest_net_pnl)} note={`${data.backtest_entries} entries`} />
        <Metric label="Matched" value={`${data.matched_entries} of ${data.live_entries}`} note={`${data.same_strikes} with the same strikes`} />
      </div>
      {data.live_versions.some((v) => v !== data.backtest_version) && <p className="bt-muted">Live trades span versions {data.live_versions.join(', ')}; this backtest used version {data.backtest_version}.</p>}
      <table className="bt-table">
        <thead><tr><th>Live entry</th><th>Backtest entry</th><th>Strikes</th><th className="num">Live net</th><th className="num">Backtest net</th></tr></thead>
        <tbody>{data.pairs.map((pair, index) => <tr key={index} className="bt-static">
          <td>{pair.live ? formatDateTime(pair.live.decided_at) : <span className="bt-muted">none</span>}</td>
          <td>{pair.backtest ? formatDateTime(pair.backtest.decided_at) : <span className="bt-muted">none</span>}</td>
          <td>{pair.live && pair.backtest ? (pair.same_strikes ? 'same' : pair.same_structure ? 'different strikes' : 'different structure') : '—'}</td>
          <td className={`num ${tone(pair.live?.net_pnl)}`}>{pair.live ? (pair.live.status === 'CLOSED' ? rupees(pair.live.net_pnl, true) : pair.live.status.replace('_', ' ').toLowerCase()) : '—'}</td>
          <td className={`num ${tone(pair.backtest?.net_pnl)}`}>{pair.backtest ? rupees(pair.backtest.net_pnl, true) : '—'}</td>
        </tr>)}</tbody>
      </table>
    </>}
  </div>
}

const WAITING = new Set(['HOLD', 'EXIT', 'EXIT_PENDING', 'ENTRY_PENDING'])

function Funnel({funnel, exits}: {funnel: Record<string, number>; exits: Record<string, number>}) {
  const entries = Object.entries(funnel).filter(([key]) => !WAITING.has(key)).sort((x, y) => y[1] - x[1])
  const total = entries.reduce((sum, [, count]) => sum + count, 0) || 1
  return <div className="bt-card">
    <h3>Why it did or didn't enter</h3>
    <p className="bt-muted bt-hint">Each bar while it held no position, the first gate that decided the outcome.</p>
    {!entries.length ? <p className="bt-muted">No bars without a position.</p> :
    <ul className="bt-bars">{entries.map(([key, count]) => <li key={key}>
      <span>{label(GATE_LABELS, key)}</span>
      <span className="bt-bar"><span style={{width: `${Math.max((count / total) * 100, 1.5)}%`}} /></span>
      <span className="bt-muted num">{count} {count === 1 ? 'bar' : 'bars'}</span>
    </li>)}</ul>}
    {Object.keys(exits).length > 0 && <p className="bt-muted bt-exits">How trades closed: {Object.entries(exits).map(([key, count]) => `${label(EXIT_LABELS, key)} ${count}`).join(' · ')}</p>}
  </div>
}

function Assumptions({run}: {run: BacktestRun}) {
  const a = (run.assumptions || {}) as Record<string, unknown>
  const lines = [
    ['Prices', 'Option bid/ask modelled from 1-minute candle closes; a candle is used only after its minute has closed.'],
    ['Fills', String(a.fills || '')],
    ['Charges', run.cost_multiplier === '1.00' || run.cost_multiplier === '1' ? 'Zerodha schedule of each trade day (options STT 0.10% before 1 Apr 2026, 0.15% after).' : `Zerodha schedule × ${run.cost_multiplier}.`],
    ['Decisions', 'The live entry, ranking and exit rules, unchanged.'],
    ['Capital needed', a.margin ? `From the broker's Zerodha margin model (NSE SPAN scenarios, exposure and expiry-day margin), reported only: no trade was skipped or rejected for margin. The capital needed adds a ${(a.margin as {safety_buffer_pct?: number}).safety_buffer_pct ?? 10}% buffer to the required deposit.` : ''],
  ].filter(([, text]) => text)
  return <details className="bt-card bt-details" open>
    <summary><h3>How this was tested</h3><ChevronDown /></summary>
    <dl>{lines.map(([name, text]) => <div key={name}><dt>{name}</dt><dd>{text.charAt(0).toUpperCase() + text.slice(1)}</dd></div>)}</dl>
    {Array.isArray(a.not_modelled) && <p className="bt-muted">Not modelled: {(a.not_modelled as string[]).join('; ')}.</p>}
    {!!run.warnings?.length && <p className="bt-muted">Notes: {run.warnings.map((w) => `${w.code.replaceAll('_', ' ').toLowerCase()} (${w.count})`).join(', ')}.</p>}
  </details>
}

function NightlySection({instanceId}: {instanceId: number}) {
  const nightly = useQuery(backtestQueries.nightly(instanceId))
  const [open, setOpen] = useState<number | null>(null)
  return <section className="bt-section">
    <header className="bt-section-head"><h2>Nightly check</h2><span className="bt-muted">Each night, the day's live decisions are replayed and compared.</span></header>
    {nightly.isLoading ? <Skeleton lines={3} /> : nightly.isError ? <ErrorState compact error={nightly.error} /> :
      !nightly.data?.length ? <p className="bt-muted">No nightly checks yet. The first one appears the morning after this strategy runs a live session.</p> :
      <ul className="bt-nightly">{nightly.data.map((check) => <NightlyRow key={check.id} check={check} open={open === check.id} onToggle={() => setOpen(open === check.id ? null : check.id)} />)}</ul>}
  </section>
}

function NightlyRow({check, open, onToggle}: {check: NightlyCheck; open: boolean; onToggle: () => void}) {
  const counts = check.counts || {}
  const sentence = check.status === 'NO_LIVE_DATA' ? 'No live evaluations that day'
    : check.status === 'FAILED' ? check.detail || 'The check could not run'
    : `${counts.matched ?? 0} of ${counts.compared ?? 0} checks matched${counts.not_compared ? ` · ${counts.not_compared} bars while holding not compared` : ''}`
  const statusTone = check.status === 'PASS' ? 'positive' : check.status === 'MISMATCH' ? 'warning' : check.status === 'FAILED' ? 'critical' : 'neutral'
  return <li className="bt-nightly-row">
    <button type="button" onClick={onToggle} disabled={!check.mismatches.length} aria-expanded={open}>
      <span className="bt-nightly-day">{day(check.session_date)}</span>
      <StatusBadge status={check.status} tone={statusTone} />
      <span className="bt-muted">{sentence}</span>
      {check.mismatches.length > 0 && <ChevronDown className="bt-chevron" />}
    </button>
    {open && <ul className="bt-mismatches">{check.mismatches.map((item, index) => <li key={index}>
      <strong>{String(item.check || '').replaceAll('_', ' ').toLowerCase()}</strong>
      {item.at ? <span className="bt-muted"> at {new Date(String(item.at)).toLocaleTimeString('en-IN', {hour: '2-digit', minute: '2-digit'})}</span> : null}
      <span> — live {formatValue(item.live ?? item.booked)}, replay {formatValue(item.replay ?? item.schedule)}</span>
    </li>)}</ul>}
  </li>
}

const formatValue = (value: unknown) => (value === undefined || value === null ? '—' : typeof value === 'object' ? JSON.stringify(value) : String(value))
