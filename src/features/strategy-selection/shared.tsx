import type {ReactNode} from 'react'
import type {Check} from './types'

const STATE_CLASS: Record<string, string> = {
  SELECTED: 'ss-selected', ELIGIBLE: 'ss-eligible', SHADOW: 'ss-shadow', AWAITING: 'ss-awaiting',
  REJECTED: 'ss-rejected', PENDING_ENTRY: 'ss-awaiting', OPEN: 'ss-eligible', FLAT: 'ss-selected',
  PENDING_EXIT: 'ss-awaiting', NOT_EVALUABLE: 'ss-rejected', ENFORCED: 'ss-enforced', RETIRED: 'ss-retired',
  INFO: 'ss-retired', PASS: 'ss-selected', FAIL: 'ss-rejected', UNAVAILABLE: 'ss-awaiting', NOT_CONFIGURED: 'ss-retired',
  RANGE: 'ss-eligible', UP_TREND: 'ss-selected', DOWN_TREND: 'ss-rejected', EXPANSION: 'ss-awaiting',
  LOW_PREMIUM: 'ss-awaiting', UNCLASSIFIED: 'ss-retired', SETTLED: 'ss-selected', PENDING: 'ss-awaiting',
}

export function StateBadge({state, rank}: {state: string; rank?: number | null}) {
  const label = state.replaceAll('_', ' ') + (rank ? ` · #${rank}` : '')
  return <span className={`ss-badge ${STATE_CLASS[state] || 'ss-retired'}`}><span aria-hidden="true" />{label}</span>
}

export function ModeBadge({mode}: {mode: string}) {
  return <span className={`ss-mode ${STATE_CLASS[mode] || 'ss-retired'}`}>{mode}</span>
}

export function Flag({flag}: {flag?: string}) {
  if (!flag) return null
  const short = flag.split(' ')[0]
  return <small className={`ss-flag ss-flag-${short.toLowerCase()}`} title={flag}>{short}</small>
}

export const dash = '—'

export function num(value: unknown, digits = 2): string {
  if (value === null || value === undefined || value === '') return dash
  const n = Number(value)
  return Number.isFinite(n) ? n.toLocaleString(undefined, {maximumFractionDigits: digits, minimumFractionDigits: 0}) : String(value)
}

export function pct(value: unknown, digits = 1): string {
  if (value === null || value === undefined) return dash
  const n = Number(value)
  return Number.isFinite(n) ? `${(n * 100).toFixed(digits)}%` : dash
}

export function inr(value: unknown): string {
  if (value === null || value === undefined) return dash
  const n = Number(value)
  return Number.isFinite(n) ? `₹${Math.round(n).toLocaleString('en-IN')}` : dash
}

export function show(value: unknown): string {
  if (value === null || value === undefined || value === '') return dash
  if (Array.isArray(value)) return value.length ? value.map(show).join(', ') : 'none'
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  if (typeof value === 'object') return JSON.stringify(value)
  if (typeof value === 'number') return num(value, 4)
  return String(value)
}

export function Tile({label, value, helper}: {label: string; value: ReactNode; helper?: ReactNode}) {
  return <div className="ss-tile"><span>{label}</span><strong>{value}</strong>{helper && <small>{helper}</small>}</div>
}

const STATUS_ICON: Record<string, string> = {PASS: '✓', FAIL: '✕', UNAVAILABLE: '?', NOT_CONFIGURED: '–', INFO: 'i'}

export function CheckLine({check}: {check: Check}) {
  return <div className={`ss-check ss-check-${check.status.toLowerCase()}`}>
    <span className="ss-check-icon" aria-label={check.status}>{STATUS_ICON[check.status] || '·'}</span>
    <div className="ss-check-body">
      <div className="ss-check-title"><strong>{check.label}</strong><code>{check.rule_id}</code><ModeBadge mode={check.mode} /></div>
      <div className="ss-check-values"><span>observed <b>{show(check.observed)}</b></span><span>{check.comparator} <b>{show(check.threshold)}</b></span></div>
      {(check.detail || check.source) && <small>{check.detail}{check.detail && check.source ? ' · ' : ''}{check.source}{check.value_status ? ` · ${check.value_status}` : ''}</small>}
    </div>
  </div>
}

export function CheckList({checks, empty = 'None'}: {checks: Check[]; empty?: string}) {
  if (!checks.length) return <p className="ss-muted">{empty}</p>
  return <div className="ss-check-list">{checks.map((c, i) => <CheckLine key={`${c.rule_id}-${c.label}-${i}`} check={c} />)}</div>
}

export function ShadowOnlyNote() {
  return <div className="ss-note ss-note-shadow">Shadow only (approved 16 Nov 2026): every candidate is evaluated and logged, but approval and execution handoff are disabled in this release. The board never places or changes an order.</div>
}
