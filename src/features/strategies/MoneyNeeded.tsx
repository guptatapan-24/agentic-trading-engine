import {useQuery} from '@tanstack/react-query'
import {CalendarClock, PiggyBank, Scale, Wallet} from 'lucide-react'
import {queries} from '../../api/queries'
import type {StrategyInstance} from '../../api/types'
import {isZerodhaSession} from '../../brokers'
import {MarginSourceBadge} from '../../components/MarginSource'
import {EmptyState, ErrorState, Freshness, Skeleton, TerminalMetric, TerminalPanel, formatInr, toNumber} from '../../components/ui'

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
    {row && !known && <EmptyState title={row.note || 'Nothing to margin yet'} description="Figures appear once the strategy selects a structure." />}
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
