import {useEffect, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {Link} from 'react-router-dom'
import {AlertTriangle, Banknote, CircleDollarSign, Landmark, LogIn, Receipt, RotateCcw, Scale, TrendingUp, Wallet, X} from 'lucide-react'
import {brokerSessionCommands, queries} from '../../api/queries'
import type {DecimalValue, FinflockFill, FinflockLedgerEntry, FinflockPosition} from '../../api/types'
import {MarginBreakdown, MarginSourceBadge} from '../../components/MarginSource'
import {DataTable, EmptyState, ErrorState, Freshness, PageHeader, Skeleton, StatusBadge, TerminalMetric, TerminalPanel, formatDateTime, formatMoney, formatNumber, toNumber} from '../../components/ui'
import {
  DEFAULT_ZERODHA_CAPITAL,
  groupIndianDigits,
  isZerodhaSession,
  parseCapitalAdjustment,
  parseRupees,
  showZerodhaLogin,
  zerodhaTokenExpiryLabel,
} from '../../brokers'
import {useSelection} from '../../stores/useSelection'
import {AccountMoneyNeededPanel} from './AccountMoneyNeeded'
import {useZerodhaLogin} from '../broker-sessions/useZerodhaLogin'

const CHARGE_LABELS: [keyof NonNullable<FinflockFill['charges']>, string][] = [
  ['brokerage', 'Brokerage'],
  ['stt', 'STT'],
  ['exchange', 'Exchange txn'],
  ['sebi', 'SEBI'],
  ['stamp', 'Stamp duty'],
  ['gst', 'GST'],
]

function trend(value: DecimalValue | undefined): 'positive' | 'negative' | 'neutral' {
  const number = toNumber(value)
  return number > 0 ? 'positive' : number < 0 ? 'negative' : 'neutral'
}

export function BrokerConsolePage() {
  const queryClient = useQueryClient()
  const selection = useSelection()
  const zerodhaSessions = selection.sessions.filter((session) => isZerodhaSession(session) && !session.deleted_at)
  const session = isZerodhaSession(selection.session) ? selection.session : zerodhaSessions[0] || null
  const account = useQuery(queries.finflockAccount(session?.id))
  const zerodhaLogin = useZerodhaLogin()
  const [capitalOpen, setCapitalOpen] = useState(false)
  const [resetOpen, setResetOpen] = useState(false)
  const currency = account.data?.currency || 'INR'
  const money = (value: DecimalValue | undefined) => formatMoney(value, currency)
  const isPaper = (account.data?.mode || session?.mode) === 'paper'
  const needsLogin = showZerodhaLogin(session)

  const chooseSession = (sessionId: string) => {
    selection.setSelectedSession(sessionId)
    const portfolio = selection.allPortfolios.find((item) => item.gateway_session_id === sessionId)
    selection.setSelectedPortfolio(portfolio?.id ?? null, portfolio?.account_id ?? null)
  }
  const refresh = async () => {
    await Promise.all(['finflock-account', 'broker-session-accounts', 'accounts', 'dashboard', 'positions'].map((key) => queryClient.invalidateQueries({queryKey: [key]})))
  }
  const capital = useMutation({
    mutationFn: ({amount, key}: {amount: string; key: string}) => brokerSessionCommands.finflockCapital(session!.id, amount, key),
    onSuccess: async () => {setCapitalOpen(false); await refresh()},
  })
  const reset = useMutation({
    mutationFn: ({initialCapital, key}: {initialCapital: string; key: string}) => brokerSessionCommands.finflockReset(session!.id, initialCapital, key),
    onSuccess: async () => {setResetOpen(false); await refresh()},
  })

  const header = <PageHeader eyebrow="FinFlock Broker" title="Broker Console" description="The virtual account behind a Zerodha session: balances, positions, fills with Zerodha charges, and the cash ledger. Money is in INR."
    actions={session ? <Freshness updatedAt={account.dataUpdatedAt} stale={account.isStale} fetching={account.isFetching} onRefresh={() => void account.refetch()} /> : undefined} />

  if (selection.loading && !selection.sessions.length) return <div className="page-stack">{header}<Skeleton lines={6} height={320} /></div>
  if (!session) return <div className="page-stack">{header}<EmptyState title="No Zerodha session" description="Start a Zerodha session on the Broker Sessions page, then log in with Zerodha." action={<Link className="button-primary" to="/broker-sessions">Open Broker Sessions</Link>} /></div>

  const positionColumns = [
    {id: 'symbol', header: 'Symbol', cell: (row: FinflockPosition) => <div className="primary-cell"><strong className="mono">{row.local_symbol || row.symbol}</strong><span>{row.exchange} · {row.product}</span></div>},
    {id: 'quantity', header: 'Qty', align: 'right' as const, className: 'mono', cell: (row: FinflockPosition) => formatNumber(row.quantity)},
    {id: 'average', header: 'Avg cost', align: 'right' as const, className: 'mono', cell: (row: FinflockPosition) => money(row.average_price)},
    {id: 'ltp', header: 'Market price', align: 'right' as const, className: 'mono', cell: (row: FinflockPosition) => money(row.last_price)},
    {id: 'unrealised', header: 'Unrealised P&L', align: 'right' as const, className: 'mono', cell: (row: FinflockPosition) => <span className={`metric-${trend(row.unrealised_pnl)}`}>{money(row.unrealised_pnl)}</span>},
    {id: 'realised', header: 'Realised P&L', align: 'right' as const, className: 'mono', cell: (row: FinflockPosition) => <span className={`metric-${trend(row.realised_pnl)}`}>{money(row.realised_pnl)}</span>},
  ]
  const fillColumns = [
    {id: 'time', header: 'Executed', cell: (row: FinflockFill) => formatDateTime(row.executed_at)},
    {id: 'symbol', header: 'Symbol', cell: (row: FinflockFill) => <div className="primary-cell"><strong className="mono">{row.local_symbol || row.symbol}</strong><span>{row.side === 'BOT' ? 'BUY' : row.side === 'SLD' ? 'SELL' : row.side}</span></div>},
    {id: 'quantity', header: 'Qty', align: 'right' as const, className: 'mono', cell: (row: FinflockFill) => formatNumber(row.quantity)},
    {id: 'price', header: 'Price', align: 'right' as const, className: 'mono', cell: (row: FinflockFill) => money(row.price)},
    {id: 'charges', header: 'Charges', align: 'right' as const, className: 'mono', cell: (row: FinflockFill) => row.charges
      ? <details className="charges-breakdown"><summary aria-label={`Charges ${row.execution_id}`}>{money(row.commission)}</summary><dl>{CHARGE_LABELS.map(([key, label]) => <div key={key}><dt>{label}</dt><dd>{money(row.charges?.[key] ?? null)}</dd></div>)}</dl></details>
      : money(row.commission)},
    {id: 'execution', header: 'Execution', cell: (row: FinflockFill) => <code>{row.execution_id}</code>},
  ]
  const ledgerColumns = [
    {id: 'at', header: 'Time', cell: (row: FinflockLedgerEntry) => formatDateTime(row.created_at)},
    {id: 'kind', header: 'Entry', cell: (row: FinflockLedgerEntry) => <div className="primary-cell"><strong>{row.kind.replaceAll('_', ' ')}</strong><span>{row.description || row.reference || '—'}</span></div>},
    {id: 'amount', header: 'Amount', align: 'right' as const, className: 'mono', cell: (row: FinflockLedgerEntry) => <span className={`metric-${trend(row.amount)}`}>{money(row.amount)}</span>},
    {id: 'balance', header: 'Balance', align: 'right' as const, className: 'mono', cell: (row: FinflockLedgerEntry) => money(row.balance_after)},
  ]
  const liveReason = 'Live accounts are real Zerodha money; capital and resets apply to paper accounts only.'

  return <div className="page-stack broker-console-page">
    {header}
    <section className="operating-strip" aria-label="Zerodha session">
      <div><span>Session</span>{zerodhaSessions.length > 1
        ? <select aria-label="Zerodha session" value={session.id} onChange={(event) => chooseSession(event.target.value)}>{zerodhaSessions.map((item) => <option key={item.id} value={item.id}>{item.display_name}</option>)}</select>
        : <strong>{session.display_name}</strong>}</div>
      <div><span>Mode</span><StatusBadge status={session.mode} /></div>
      <div><span>Status</span><StatusBadge status={session.status} /></div>
      <div><span>Kite token</span><strong>{zerodhaTokenExpiryLabel(session.zerodha_token_expires_at)}</strong></div>
      <div><span>Account</span><strong className="mono">{account.data?.account_id || '—'}</strong></div>
    </section>
    {needsLogin && <div className="inline-warning" role="status"><AlertTriangle /><div><strong>Broker not connected — log in with Zerodha</strong><p>Without today's Kite login there are no live prices, so orders cannot fill and marks may be stale.</p></div><button className="button-primary" disabled={zerodhaLogin.isPending} onClick={() => zerodhaLogin.mutate(session.id)}><LogIn />Login with Zerodha</button></div>}
    {zerodhaLogin.isError && <ErrorState title="Zerodha login could not start" error={zerodhaLogin.error} compact />}

    {account.isLoading ? <Skeleton lines={6} height={320} /> : account.isError && !account.data
      ? <ErrorState title={needsLogin ? 'Broker not connected — log in with Zerodha' : 'FinFlock account is unavailable'} error={account.error} onRetry={() => void account.refetch()} />
      : account.data ? <>
        {account.isError && <ErrorState title="Showing the last loaded account; the latest refresh failed" error={account.error} compact />}
        <section className="metric-grid" aria-label="FinFlock account metrics">
          <TerminalMetric label="Net value" value={money(account.data.net_liquidation)} icon={<Landmark />} helper={`Started with ${money(account.data.initial_capital)}`} />
          <TerminalMetric label="Cash" value={money(account.data.cash)} icon={<Banknote />} />
          <TerminalMetric label="Available funds" value={money(account.data.available_funds)} icon={<Wallet />} />
          <TerminalMetric label="Margin used" value={money(account.data.margin_used)} icon={<Scale />} helper={toNumber(account.data.margin_used) > 0
            ? <><MarginSourceBadge source={account.data.margin_source} /><MarginBreakdown breakdown={account.data.margin_breakdown} marginUsed={account.data.margin_used} money={money} /></>
            : undefined} />
          <TerminalMetric label="Realised P&L" value={money(account.data.realised_pnl)} icon={<CircleDollarSign />} trend={trend(account.data.realised_pnl)} />
          <TerminalMetric label="Unrealised P&L" value={money(account.data.unrealised_pnl)} icon={<TrendingUp />} trend={trend(account.data.unrealised_pnl)} />
          <TerminalMetric label="Charges today" value={money(account.data.charges_today)} icon={<Receipt />} />
          <TerminalMetric label="Charges total" value={money(account.data.charges_total)} icon={<Receipt />} />
        </section>
        <section className="terminal-panel" aria-label="Account actions">
          <header className="panel-header"><div><h2>Virtual account</h2><p>{isPaper ? 'Paper account: add or withdraw virtual capital, or reset to a fresh starting balance.' : liveReason}</p></div></header>
          <div className="session-actions">
            <button className="button-secondary" disabled={!isPaper} title={isPaper ? undefined : liveReason} onClick={() => {capital.reset(); setCapitalOpen(true)}}><Banknote />Add / withdraw virtual capital</button>
            <button className="button-danger-subtle" disabled={!isPaper} title={isPaper ? undefined : liveReason} onClick={() => {reset.reset(); setResetOpen(true)}}><RotateCcw />Reset account</button>
          </div>
        </section>
        {session.mode === 'paper' && session.status === 'CONNECTED' && <AccountMoneyNeededPanel sessionId={session.id} />}
        <TerminalPanel id="finflock-positions" title="Positions" description={`${account.data.positions.length} open or closed today`}>
          <DataTable rows={account.data.positions} columns={positionColumns} getRowKey={(row) => `${row.exchange}:${row.local_symbol || row.symbol}:${row.product}`} emptyTitle="No positions" />
        </TerminalPanel>
        <TerminalPanel id="finflock-fills" title="Recent fills" description="Simulated fills with the Zerodha charge breakdown (open a charge to see it)">
          <DataTable rows={account.data.recent_fills} columns={fillColumns} getRowKey={(row) => row.execution_id} emptyTitle="No fills yet" />
        </TerminalPanel>
        <TerminalPanel id="finflock-ledger" title="Cash ledger" description="Latest cash entries, newest first">
          <DataTable rows={account.data.ledger} columns={ledgerColumns} getRowKey={(row) => `${row.created_at}:${row.kind}:${row.reference}:${row.amount}`} emptyTitle="No ledger entries" />
        </TerminalPanel>
      </> : null}

    {capitalOpen && <CapitalDialog currency={currency} pending={capital.isPending} error={capital.error} onClose={() => setCapitalOpen(false)} onSubmit={(amount, key) => capital.mutate({amount, key})} />}
    {resetOpen && <ResetDialog initialCapital={account.data?.initial_capital ?? session.initial_capital ?? null} pending={reset.isPending} error={reset.error} onClose={() => setResetOpen(false)} onSubmit={(initialCapital, key) => reset.mutate({initialCapital, key})} />}
  </div>
}

function CapitalDialog({currency, pending, error, onClose, onSubmit}: {currency: string; pending: boolean; error: unknown; onClose: () => void; onSubmit: (amount: string, idempotencyKey: string) => void}) {
  const [direction, setDirection] = useState<'add' | 'withdraw'>('add')
  const [amount, setAmount] = useState('')
  // One key per dialog: a retried submit of the same request is applied once.
  const [key] = useState(() => crypto.randomUUID())
  const parsed = parseCapitalAdjustment(amount)
  const valid = parsed !== null && parsed > 0
  const signed = valid ? (direction === 'withdraw' ? -parsed : parsed).toFixed(2) : null
  return <div className="dialog-layer" role="presentation">
    <form className="confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="capital-title" onSubmit={(event) => {event.preventDefault(); if (signed && !pending) onSubmit(signed, key)}}>
      <header><Banknote /><div><h2 id="capital-title">Add / withdraw virtual capital</h2><p>Paper money only. The change is recorded in the cash ledger.</p></div><button type="button" className="icon-button" aria-label="Close capital dialog" onClick={onClose}><X /></button></header>
      <fieldset className="mode-control"><legend>Direction</legend><label><input type="radio" name="capital-direction" checked={direction === 'add'} onChange={() => setDirection('add')} />Add</label><label><input type="radio" name="capital-direction" checked={direction === 'withdraw'} onChange={() => setDirection('withdraw')} />Withdraw</label></fieldset>
      <label>Amount (₹)<input aria-label="Capital amount" inputMode="decimal" value={amount} onChange={(event) => setAmount(event.target.value)} onBlur={() => {const value = parseRupees(amount); if (value !== null) setAmount(groupIndianDigits(value))}} placeholder="1,00,000" autoFocus /></label>
      {amount && !valid && <span className="field-error">Enter a positive rupee amount, for example 1,00,000.</span>}
      {error ? <ErrorState title="Capital change failed" error={error} compact /> : null}
      <footer><button type="button" className="button-secondary" onClick={onClose}>Go back</button><button type="submit" className="button-primary" disabled={pending || !valid}>{pending ? 'Working…' : signed ? `${direction === 'add' ? 'Add' : 'Withdraw'} ${formatMoney(Math.abs(Number(signed)), currency)}` : 'Apply'}</button></footer>
    </form>
  </div>
}

function ResetDialog({initialCapital, pending, error, onClose, onSubmit}: {initialCapital: DecimalValue; pending: boolean; error: unknown; onClose: () => void; onSubmit: (initialCapital: string, idempotencyKey: string) => void}) {
  const [capital, setCapital] = useState(() => groupIndianDigits(toNumber(initialCapital) > 0 ? toNumber(initialCapital) : DEFAULT_ZERODHA_CAPITAL))
  const [confirmed, setConfirmed] = useState(false)
  const [key] = useState(() => crypto.randomUUID())
  useEffect(() => setConfirmed(false), [capital])
  const parsed = parseRupees(capital)
  const valid = parsed !== null && parsed > 0
  return <div className="dialog-layer" role="presentation">
    <form className="confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="reset-title" onSubmit={(event) => {event.preventDefault(); if (valid && confirmed && !pending) onSubmit(parsed.toFixed(2), key)}}>
      <header><AlertTriangle /><div><h2 id="reset-title">Reset the paper account?</h2><p>Positions, fills, P&amp;L and charges are cleared and cash starts again at the amount below. The Broker refuses a reset while orders are open.</p></div><button type="button" className="icon-button" aria-label="Close reset dialog" onClick={onClose}><X /></button></header>
      <label>Starting capital (₹)<input aria-label="Reset starting capital" inputMode="decimal" value={capital} onChange={(event) => setCapital(event.target.value)} onBlur={() => {if (parsed !== null) setCapital(groupIndianDigits(parsed))}} /></label>
      {!valid && <span className="field-error">Enter a positive rupee amount, for example 10,00,000.</span>}
      <label className="checkbox-row"><input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />I understand this erases the paper account history.</label>
      {error ? <ErrorState title="Reset failed" error={error} compact /> : null}
      <footer><button type="button" className="button-secondary" onClick={onClose}>Go back</button><button type="submit" className="button-danger" disabled={pending || !valid || !confirmed}>{pending ? 'Working…' : 'Reset account'}</button></footer>
    </form>
  </div>
}
