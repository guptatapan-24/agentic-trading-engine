import type {Check} from './types'

export const STAGES = ['UNSUITABLE', 'NO_SIGNAL', 'REJECTED', 'AWAITING_DATA', 'VALIDATED', 'APPROVED_FOR_REVIEW', 'EXECUTION_ELIGIBLE']
export const STAGE_LABEL: Record<string, string> = {
  UNSUITABLE: 'Unsuitable', NO_SIGNAL: 'No signal', REJECTED: 'Rejected', AWAITING_DATA: 'Awaiting data',
  VALIDATED: 'Validated (risk blocked)', APPROVED_FOR_REVIEW: 'Approved for review', EXECUTION_ELIGIBLE: 'Execution eligible',
}
export const REGIME_LABEL = (r?: string | null) => (r || 'UNAVAILABLE').replaceAll('_', ' ')

const STAGE_TONE: Record<string, string> = {
  EXECUTION_ELIGIBLE: 'se-tone-positive', APPROVED_FOR_REVIEW: 'se-tone-accent', VALIDATED: 'se-tone-violet',
  AWAITING_DATA: 'se-tone-warning', REJECTED: 'se-tone-critical', NO_SIGNAL: 'se-tone-neutral', UNSUITABLE: 'se-tone-neutral',
}

export function StageBadge({stage}: {stage: string}) {
  return <span className={`se-badge ${STAGE_TONE[stage] || 'se-tone-neutral'}`}><span />{STAGE_LABEL[stage] || stage}</span>
}

export function FitBadge({fit}: {fit?: string | null}) {
  const tone = fit === 'SUITABLE' ? 'se-tone-positive' : fit === 'CONDITIONAL' ? 'se-tone-warning' : 'se-tone-neutral'
  return <span className={`se-badge ${tone}`}><span />{fit || 'Not evaluated'}</span>
}

export function ModeTag({mode}: {mode?: string | null}) {
  return <span className={`se-mode se-mode-${(mode || 'NA').toLowerCase()}`}>{mode || '—'}</span>
}

export function inr(v: unknown, digits = 0): string {
  if (v === null || v === undefined || v === '' || Number.isNaN(Number(v))) return '—'
  return '₹' + Number(v).toLocaleString('en-IN', {maximumFractionDigits: digits, minimumFractionDigits: digits})
}
export function num(v: unknown, digits = 2): string {
  if (v === null || v === undefined || v === '' || Number.isNaN(Number(v))) return '—'
  return Number(v).toLocaleString('en-IN', {maximumFractionDigits: digits})
}
export function pct(v: unknown, digits = 1): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return `${(Number(v) * 100).toFixed(digits)}%`
}
export function when(v?: string | null): string {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return String(v)
  return d.toLocaleString('en-IN', {day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false})
}
export function value(v: unknown): string {
  if (v === null || v === undefined) return '—'
  if (Array.isArray(v)) return v.length ? v.map(value).join(', ') : 'none'
  if (typeof v === 'number') return num(v, 4)
  if (typeof v === 'object') return JSON.stringify(v)
  return String(v)
}

export function CheckRows({checks}: {checks: Check[]}) {
  if (!checks.length) return <p className="se-muted">None</p>
  return <table className="se-table se-checks"><tbody>{checks.map((c, i) => <tr key={`${c.rule_id}-${i}`} className={`se-check-${c.status.toLowerCase()}`}>
    <td className="se-check-icon">{c.status === 'PASS' ? '✓' : c.status === 'FAIL' ? '✕' : c.status === 'INFO' ? 'i' : '…'}</td>
    <td><b>{c.label}</b> <span className={`se-mode se-mode-${c.mode.toLowerCase()}`}>{c.mode}</span>
      <div className="se-sub">{c.rule_id} · {c.source}{c.value_status ? ` · ${c.value_status}` : ''}{c.detail ? ` · ${c.detail}` : ''}</div></td>
    <td className="se-mono">{value(c.observed)} {c.comparator} {value(c.threshold)}</td></tr>)}</tbody></table>
}

export function groupChecks(checks: Check[], risk: Check[]) {
  return {
    failed: checks.filter((c) => c.blocks),
    awaiting: checks.filter((c) => c.awaits),
    risk,
    shadow: checks.filter((c) => c.shadow_fail),
    passed: checks.filter((c) => c.mode === 'ENFORCED' && c.status === 'PASS'),
    other: checks.filter((c) => !c.blocks && !c.awaits && !c.shadow_fail && !(c.mode === 'ENFORCED' && c.status === 'PASS')),
  }
}
