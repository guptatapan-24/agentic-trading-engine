import {useQuery} from '@tanstack/react-query'
import {Link} from 'react-router-dom'
import {CalendarClock, PiggyBank, Scale, Wallet} from 'lucide-react'
import {queries} from '../../api/queries'
import type {StrategyInstance} from '../../api/types'
import {isZerodhaSession} from '../../brokers'
import {MarginSourceBadge} from '../../components/MarginSource'
import {EmptyState, ErrorState, Freshness, Skeleton, StatusBadge, TerminalMetric, TerminalPanel, formatInr, toNumber} from '../../components/ui'
import {backtestQueries} from '../backtest/queries'

const day = (value: string) => new Intl.DateTimeFormat('en-IN', {day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC'}).format(new Date(value))

/** Money an option strategy needs on its Zerodha paper account. The broker margins paper sessions only. */
export function MoneyNeededPanel({strategy}: {strategy: StrategyInstance}) {
  const sessions = useQuery(queries.brokerSessions())
  const session = sessions.data?.find((item) => item.id === strategy.gateway_session_id)
  const applies = Boolean(strategy.option_execution && session && isZerodhaSession(session) && session.mode === 'paper')
  const query = useQuery({...queries.strategyCapital(strategy.id), enabled: applies && strategy.id > 0})
  if (!applies) return null

  const data = query.data
  const row = data?.strategy
  const short = Boolean(data?.short)
  const known = Boolean(row && row.source !== 'none')
  return <TerminalPanel id="money-needed" title="Money needed" className="detail-wide"
    description="What this strategy needs in the account to avoid a margin shortfall. Shown for information; it does not block orders."
    badge={row && known ? <MarginSourceBadge source={row.source} /> : undefined}
    actions={<Freshness updatedAt={query.dataUpdatedAt} stale={query.isStale} fetching={query.isFetching} onRefresh={() => void query.refetch()} />}>
    {query.isLoading ? <Skeleton lines={3} /> : null}
    {query.isError && <ErrorState title={data ? 'Showing the last figures; the latest refresh failed' : 'Money needed is unavailable'} error={query.error} onRetry={() => void query.refetch()} compact />}
    {row && !known && <BacktestMoneyNeeded strategy={strategy} available={data?.account.available_funds ?? null} note={row.note} />}
    {query.isError && !data && !toNumber(strategy.attributed_quantity) && <BacktestMoneyNeeded strategy={strategy} available={null} />}
    {data && row && known && <>
      {short && <p className="money-short" role="alert">The account is {formatInr(Math.abs(toNumber(data.headroom)))} short for this strategy. Add money or trade fewer lots.</p>}
      <div className="metric-grid">
        <TerminalMetric label="Margin now" value={formatInr(row.margin_now)} icon={<Scale />} helper={row.holding ? 'Blocked for the open position' : 'No position open'} />
        <TerminalMetric label="Margin on expiry day" value={formatInr(row.margin_expiry_day)} icon={<CalendarClock />} helper={row.holding ? 'If still held on expiry day' : 'Shown while a position is open'} />
        <TerminalMetric label="Recommended money" value={formatInr(row.recommended)} icon={<PiggyBank />} helper={row.entry_cash_next_entry === null ? 'Includes a safety buffer' : `Next entry needs ${formatInr(row.entry_cash_next_entry)}`} />
        <TerminalMetric label="Headroom in the account" value={formatInr(data.headroom)} icon={<Wallet />} trend={short ? 'negative' : 'neutral'} helper="Other strategies’ needs not counted" />
      </div>
      {row.problems.length > 0 && <ul className="money-problems">{row.problems.map((problem) => <li key={problem}>{problem}</li>)}</ul>}
    </>}
  </TerminalPanel>
}

/**
 * Before the strategy has picked a structure the broker has nothing to margin. The latest finished backtest says what
 * it needed over its dates. `available` is null when the account could not be read; no headroom is shown then.
 */
function BacktestMoneyNeeded({strategy, available, note}: {strategy: StrategyInstance; available: string | number | null; note?: string}) {
  const runs = useQuery(backtestQueries.runs(strategy.id))
  const latest = runs.data?.find((run) => run.status === 'DONE')
  const detail = useQuery(backtestQueries.run(latest?.id ?? null))
  if (runs.isLoading || detail.isLoading) return <Skeleton lines={2} />
  const run = detail.data
  const capital = run?.summary?.capital
  const recommended = toNumber(capital?.recommended_deposit)
  if (!run || !capital || recommended <= 0) {
    return <EmptyState title={note || 'No live figure yet'} description="Figures appear once the strategy selects a structure. A backtest gives an estimate before that."
      action={<Link className="button-secondary" to={`/strategies/${strategy.id}?tab=backtest`}>Run a backtest</Link>} />
  }
  const headroom = available === null ? null : toNumber(available) - recommended
  const lots = toNumber(capital.lots)
  const trades = run.summary?.trades ?? 0
  const changed = run.version_number !== strategy.version
  return <>
    <p className="money-estimate"><StatusBadge status="Backtest estimate" tone="info" /><span>{note ? `${note}. ` : ''}From the latest backtest, {day(run.date_from)} to {day(run.date_to)}, {lots} {lots === 1 ? 'lot' : 'lots'}, {trades} {trades === 1 ? 'trade' : 'trades'}. A short backtest can understate the need.</span></p>
    {changed && <p className="money-estimate">The strategy’s settings have changed since that backtest; run it again for a current figure.</p>}
    {headroom !== null && headroom < 0 && <p className="money-short" role="alert">The account is {formatInr(-headroom)} short of this estimate. Add money or trade fewer lots.</p>}
    <div className="metric-grid">
      <TerminalMetric label="Recommended money" value={formatInr(capital.recommended_deposit)} icon={<PiggyBank />} helper="Peak need plus a safety buffer" />
      <TerminalMetric label="Peak need in the backtest" value={formatInr(capital.required_deposit)} icon={<Scale />} helper="The most it needed on any day" />
      {headroom !== null && <TerminalMetric label="Headroom in the account" value={formatInr(headroom)} icon={<Wallet />} trend={headroom < 0 ? 'negative' : 'neutral'} helper="Other strategies’ needs not counted" />}
    </div>
  </>
}
