import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {AlertTriangle, X} from 'lucide-react'
import {mutationOptions, request} from '../../api/client'
import {ErrorState, Skeleton} from '../../components/ui'

export type BooksCleanupPlan = {
  portfolio_id: number
  broker_positions_as_of: string | null
  enabled_strategies: string[]
  positions: {strategy_id: number; strategy: string; instrument_id: number; symbol: string; quantity: string; average_cost: string; broker_quantity: string}[]
  orders: {id: number; internal_id: string; side: string; quantity: string; symbol: string; status: string}[]
  affected_strategy_ids: number[]
  fingerprint: string
  blockers: string[]
  can_apply: boolean
}

type Result = BooksCleanupPlan & {voided_positions: number; closed_orders: number; measured_from: string}

// errorfixx.md F8: one-time clean-up after the paper broker account was reset. Shows exactly what would change,
// and applies only that plan (the fingerprint makes the server refuse if anything moved since the preview).
export function BooksCleanupDialog({portfolioId, open, onClose}: {portfolioId: number; open: boolean; onClose: () => void}) {
  const queryClient = useQueryClient()
  const url = `portfolios/${portfolioId}/books-cleanup/`
  const plan = useQuery({queryKey: ['books-cleanup', portfolioId], queryFn: () => request<BooksCleanupPlan>(url), enabled: open, staleTime: 0, gcTime: 0})
  const apply = useMutation({
    mutationFn: (fingerprint: string) => request<Result>(url, mutationOptions('POST', {fingerprint})),
    onSuccess: async () => {
      await queryClient.invalidateQueries({queryKey: ['strategy-instances']})
      await queryClient.invalidateQueries({queryKey: ['dashboard']})
    },
  })
  if (!open) return null
  const close = () => {apply.reset(); onClose()}
  const data = plan.data
  const nothing = data && !data.positions.length && !data.orders.length
  return <div className="dialog-layer" role="presentation">
    <form className="confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="books-cleanup-title" onSubmit={(event) => {event.preventDefault(); if (data?.can_apply) apply.mutate(data.fingerprint)}}>
      <header><AlertTriangle /><div><h2 id="books-cleanup-title">Clean up strategy books</h2><p>Use this once after the paper broker account was reset. Positions the broker no longer holds are closed at the price they were opened at, so no profit or loss is added. Open orders are closed. Past trades and P&amp;L stay. The scorecard restarts from today.</p></div><button type="button" className="icon-button" aria-label="Close clean-up" onClick={close}><X /></button></header>
      {apply.isSuccess ? <p role="status">Done: {apply.data.voided_positions} positions closed, {apply.data.closed_orders} orders closed. You can turn strategies on again.</p>
        : plan.isLoading ? <Skeleton lines={3} height={120} />
        : plan.isError ? <ErrorState error={plan.error} onRetry={() => void plan.refetch()} compact />
        : data && <div className="page-stack">
          {data.blockers.map((text) => <p key={text} role="alert">{text}</p>)}
          {nothing ? <p>Nothing to clean up: the strategy books match the broker.</p> : <>
            {data.positions.length > 0 && <div><strong>Positions to close</strong><ul>{data.positions.map((row) => <li key={`${row.strategy_id}-${row.instrument_id}`} className="mono">{row.strategy}: {row.symbol} {row.quantity} at {row.average_cost} (broker holds {row.broker_quantity})</li>)}</ul></div>}
            {data.orders.length > 0 && <div><strong>Orders to close</strong><ul>{data.orders.map((row) => <li key={row.id} className="mono">{row.internal_id.slice(0, 10)} {row.side} {row.quantity} {row.symbol} ({row.status})</li>)}</ul></div>}
          </>}
          {data.broker_positions_as_of && <p>Broker positions as of {new Date(data.broker_positions_as_of).toLocaleString()}</p>}
        </div>}
      {apply.isError && <ErrorState title="Clean-up refused" error={apply.error} onRetry={() => void plan.refetch()} compact />}
      <footer><button type="button" className="button-secondary" onClick={close}>{apply.isSuccess ? 'Close' : 'Go back'}</button>{!apply.isSuccess && <button type="submit" className="button-danger" disabled={!data?.can_apply || apply.isPending}>{apply.isPending ? 'Working…' : 'Confirm clean-up'}</button>}</footer>
    </form>
  </div>
}
