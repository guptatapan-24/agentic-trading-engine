import {useQuery} from '@tanstack/react-query'
import {CalendarClock, PiggyBank, Scale, Wallet} from 'lucide-react'
import {Link} from 'react-router-dom'
import {queries} from '../../api/queries'
import type {StrategyMoney} from '../../api/types'
import {MarginSourceBadge} from '../../components/MarginSource'
import {DataTable, ErrorState, Freshness, Skeleton, StatusBadge, TerminalMetric, TerminalPanel, formatInr, toNumber} from '../../components/ui'

const columns = [
  {id: 'name', header: 'Strategy', cell: (row: StrategyMoney) => <div className="primary-cell"><strong><Link to={`/strategies/${row.instance_id}`}>{row.name}</Link></strong><span>{row.holding ? 'Holding a position' : 'No position open'}</span></div>},
  {id: 'state', header: 'State', cell: (row: StrategyMoney) => <StatusBadge status={row.state} />},
  {id: 'now', header: 'Margin now', align: 'right' as const, className: 'mono', cell: (row: StrategyMoney) => formatInr(row.margin_now)},
  {id: 'expiry', header: 'On expiry day', align: 'right' as const, className: 'mono', cell: (row: StrategyMoney) => formatInr(row.margin_expiry_day)},
  {id: 'recommended', header: 'Recommended', align: 'right' as const, className: 'mono', cell: (row: StrategyMoney) => formatInr(row.recommended)},
  {id: 'source', header: 'Source', cell: (row: StrategyMoney) => row.source === 'none' ? 'No structure yet' : <MarginSourceBadge source={row.source} />},
]

/** Money needed by every option strategy on this paper account together. */
export function AccountMoneyNeededPanel({sessionId}: {sessionId: string}) {
  const query = useQuery(queries.accountMoneyNeeded(sessionId))
  const data = query.data
  const count = data?.strategies.length ?? 0
  const missing = data?.strategies.filter((row) => row.recommended === null).length ?? 0
  return <TerminalPanel id="finflock-money-needed" title="Money needed for all strategies"
    description="Every option strategy on this account added up, disabled ones included. Shown for information; it does not block orders."
    actions={<Freshness updatedAt={query.dataUpdatedAt} stale={query.isStale} fetching={query.isFetching} onRefresh={() => void query.refetch()} />}>
    {query.isLoading && <Skeleton lines={3} />}
    {query.isError && <ErrorState title={data ? 'Showing the last total; the latest refresh failed' : 'The total is unavailable'} error={query.error} onRetry={() => void query.refetch()} compact />}
    {data && <>
      {data.short && <p className="money-short" role="alert">The account is {formatInr(Math.abs(toNumber(data.headroom)))} short of what all its strategies need together.</p>}
      {missing > 0 && <p className="money-estimate">{missing} of {count} strategies {missing === 1 ? 'has' : 'have'} no figure and {missing === 1 ? 'is' : 'are'} not in the total.</p>}
      {count > missing && <div className="metric-grid">
        <TerminalMetric label="Recommended in total" value={formatInr(data.totals.recommended)} icon={<PiggyBank />} helper="To run them all at once" />
        <TerminalMetric label="Margin now" value={formatInr(data.totals.margin_now)} icon={<Scale />} helper="Blocked for open positions" />
        <TerminalMetric label="Margin on expiry day" value={formatInr(data.totals.margin_expiry_day)} icon={<CalendarClock />} helper="If positions are still held" />
        <TerminalMetric label="Headroom in the account" value={formatInr(data.headroom)} icon={<Wallet />} trend={data.short ? 'negative' : 'neutral'} helper="After every strategy’s needs" />
      </div>}
      <DataTable rows={data.strategies} columns={columns} getRowKey={(row) => row.instance_id} emptyTitle="No option strategies on this account" />
    </>}
  </TerminalPanel>
}
