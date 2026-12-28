import type {FinflockMarginBreakdown} from '../api/types'
import {StatusBadge, type StatusTone} from './ui/StatusBadge'
import {toNumber} from './ui/format'

/** Where a margin figure came from. Only `kite` is Zerodha's own number. */
const SOURCES: Record<string, {label: string; tone: StatusTone; title: string}> = {
  kite: {label: 'Zerodha exact', tone: 'positive', title: 'Zerodha’s own margin for these positions'},
  model: {label: 'Model estimate', tone: 'warning', title: 'Zerodha did not answer; estimated by the margin model'},
  fallback: {label: 'Rough estimate', tone: 'warning', title: 'Neither Zerodha nor the margin model could answer; a flat share of the contract value is used'},
}
const UNKNOWN = {label: 'Unknown', tone: 'neutral' as StatusTone, title: 'The broker did not say where this margin came from'}

export function MarginSourceBadge({source}: {source?: string | null}) {
  const {label, tone, title} = SOURCES[source || ''] || UNKNOWN
  return <span title={title}><StatusBadge status={label} tone={tone} /></span>
}

/** The parts of the account's margin. A source without parts (the rough estimate) shows only what is known. */
export function MarginBreakdown({breakdown, marginUsed, money}: {breakdown?: FinflockMarginBreakdown | null; marginUsed: string | number | null; money: (value: string | number | null | undefined) => string}) {
  if (!breakdown || breakdown.total === undefined || breakdown.total === null) return null
  // The breakdown covers positions; the rest of "Margin used" is held for working orders.
  const orders = toNumber(marginUsed) - toNumber(breakdown.total)
  const rows: [string, string | number | null | undefined][] = [
    ['SPAN', breakdown.span], ['Exposure', breakdown.exposure], ['Expiry day', breakdown.additional],
    ['Intraday equity', toNumber(breakdown.mis) > 0 ? breakdown.mis : null],
    ['Open orders', orders >= 0.01 ? orders : null],
  ]
  const shown = rows.filter(([, value]) => value !== null && value !== undefined)
  if (!shown.length) return null
  return <dl className="margin-breakdown">{shown.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{money(value)}</dd></div>)}</dl>
}
