import {useQuery} from '@tanstack/react-query'
import {ErrorState, Skeleton} from '../../components/ui'
import {engineQueries} from './queries'
import {ModeTag, inr, num, when} from './shared'

const ACCOUNT_FIELDS = ['NetLiquidation', 'AvailableFunds', 'BuyingPower', 'InitMarginReq', 'UnrealizedPnL']

export function PortfolioTab() {
  const q = useQuery(engineQueries.portfolio())
  if (q.isLoading) return <Skeleton lines={6} height={360} />
  if (q.error || !q.data) return <ErrorState title="Portfolio unavailable" error={q.error} onRetry={() => void q.refetch()} />
  const {account, account_as_of, broker_positions, engine_positions, performance, note} = q.data
  const brokerError = !Array.isArray(broker_positions) ? broker_positions.error : null
  const broker = Array.isArray(broker_positions) ? broker_positions : []

  return <div className="se-exec">
    <section className="panel se-section">
      <h3>Account (IBKR){account_as_of ? ` · as of the latest evaluation ${when(account_as_of)}` : ''}</h3>
      {!account ? <p className="se-muted">Account summary unavailable (IBKR not connected or not evaluated yet).</p> :
        <div className="se-tiles">{ACCOUNT_FIELDS.map((k) => <div key={k}><span>{k.replace(/([A-Z])/g, ' $1').trim()}</span><strong>{inr(account[k])}</strong></div>)}</div>}
    </section>
    <section className="panel se-section">
      <h3>Engine positions</h3>
      <p className="se-muted">Opened by this engine; labelled PAPER or LIVE.</p>
      {!engine_positions.length ? <p className="se-muted">No engine positions.</p> :
        <div className="se-scroll"><table className="se-table"><thead><tr><th>Strategy</th><th>Position</th><th>Status</th><th>Mode</th><th>Opened</th><th>Legs</th>
          <th>Entry net</th><th>Qty</th><th>Max loss</th><th>Open P&amp;L</th><th>Realised P&amp;L</th><th>Exit rule</th></tr></thead>
          <tbody>{engine_positions.map((p) => { const legs = JSON.parse(p.legs || '[]') as {side: string; strike?: number; right?: string; expiry?: string; symbol?: string}[]
            return <tr key={p.position_id}><td>{p.strategy}</td><td className="se-mono">{p.position_id}</td><td>{p.status}</td><td><ModeTag mode={p.mode} /></td>
              <td>{when(p.opened_at)}</td><td className="se-sub">{legs.map((l) => `${l.side[0]} ${l.strike ?? ''}${l.right ?? l.symbol ?? ''}`).join(' / ')}</td>
              <td className="se-mono">{num(p.entry_net)}</td><td className="se-mono">{num(p.quantity, 0)}</td><td className="se-mono">{inr(p.max_loss)}</td>
              <td className="se-mono">{p.status === 'OPEN' ? inr(p.unrealised_pnl) : '—'}</td><td className="se-mono">{inr(p.realised_pnl)}</td><td>{p.exit_rule || '—'}</td></tr> })}</tbody></table></div>}
    </section>
    <section className="panel se-section">
      <h3>Broker positions</h3>
      <p className="se-muted">Everything IBKR reports for the account, including positions not opened by this engine.</p>
      {brokerError && <div className="se-note se-note-warning">{brokerError}</div>}
      {!broker.length ? <p className="se-muted">No broker positions reported.</p> :
        <table className="se-table"><thead><tr><th>Symbol</th><th>Type</th><th>Expiry</th><th>Strike</th><th>Right</th><th>Position</th><th>Avg cost</th><th>Market</th></tr></thead>
          <tbody>{broker.map((p) => <tr key={`${p.account}-${p.con_id}`}><td>{p.symbol}</td><td>{p.sec_type}</td><td>{p.expiry || '—'}</td><td className="se-mono">{num(p.strike)}</td>
            <td>{p.right || '—'}</td><td className="se-mono">{num(p.position, 0)}</td><td className="se-mono">{num(p.avg_cost)}</td><td className="se-mono">{num(p.market_price)}</td></tr>)}</tbody></table>}
    </section>
    <section className="panel se-section">
      <h3>Strategy-level results</h3>
      <p className="se-muted">{note}</p>
      {!performance.length ? <p className="se-muted">No closed engine trades yet.</p> :
        <table className="se-table"><thead><tr><th>Strategy</th><th>Mode</th><th>Trades</th><th>Wins</th><th>Net P&amp;L</th></tr></thead>
          <tbody>{performance.map((r) => <tr key={`${r.strategy}-${r.mode}`}><td>{r.strategy}</td><td><ModeTag mode={r.mode} /></td><td>{r.trades}</td><td>{r.wins}</td><td className="se-mono">{inr(r.net_pnl)}</td></tr>)}</tbody></table>}
    </section>
  </div>
}
