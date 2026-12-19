import type {StrategyExecutionWorkflow, StrategyExitAudit, StrategyLedgerRow, StrategyPositionTag, StrategyTimelineItem} from '../../api/types'

// Pure helpers for the ATR-band screens (ATR band plan, Phase 9). Everything here reads what the backend recorded;
// a figure the backend did not send is reported as missing, never worked out here.

function num(value: unknown) {
  if (value === null || value === undefined || value === '') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

/** `p = 0.22 (105 to support, 365 to resistance)`: where the spot sits in the band, as the backend stored it.
 * Null when the row has no stored band (a row from before the band record), so the caller can keep its old text. */
export function bandPositionText(row: Pick<StrategyLedgerRow, 'position_in_band' | 'to_support' | 'to_resistance'>): string | null {
  const p = num(row.position_in_band), toSupport = num(row.to_support), toResistance = num(row.to_resistance)
  if (p === null || toSupport === null || toResistance === null) return null
  return `p = ${p.toFixed(2)} (${toSupport.toFixed(0)} to support, ${toResistance.toFixed(0)} to resistance)`
}

const BAND_GATE_PREFIX = /^BAND_GATE:\s*/
// The reasons are joined with ", ", and one of them (OFF_CENTRE) carries a detail that has a comma of its own, so a
// comma only separates two reasons when the next word is a reason code.
const REASON_SEPARATOR = /,\s+(?=[A-Z][A-Z_]{3,}(?:\s|$))/

/** The reasons of a candidate the band entry gate refused (`BAND_GATE: A, B`), or null for any other refusal. */
export function bandGateReasons(rejection: string | null | undefined): string[] | null {
  if (!rejection || !BAND_GATE_PREFIX.test(rejection)) return null
  const reasons = rejection.replace(BAND_GATE_PREFIX, '').split(REASON_SEPARATOR).map((item) => item.trim()).filter(Boolean)
  return reasons.length ? reasons : null
}

const BAND_GATE_WORDS: Record<string, string> = {
  EV_NOT_POSITIVE: 'Net expected value is not above its floor',
  POP_BELOW_FLOOR: 'Probability of profit is below the family floor',
  TQS_BELOW_THRESHOLD: 'TQS is below the profile threshold',
  COOLDOWN_AFTER_STOP: 'A stop earlier this session blocks a new entry',
  BAND_ROLLED_RECHECK: 'The band changed a moment ago; waiting one evaluation',
  POST_STOP_RPS_BELOW: 'The last session had a stop and RPS is below the post-stop minimum',
  OFF_CENTRE: 'Spot is not near the middle of the band',
  NO_PUT_WALL_AT_SUPPORT: 'No put OI wall near the band support',
  NO_CALL_WALL_AT_RESISTANCE: 'No call OI wall near the band resistance',
  SHORTS_INSIDE_BAND: 'A short strike sits inside the band',
  BAND_STALE: 'Band is stale',
  BAND_LATE: 'Band was built after 09:15',
  NEAR_ATM_LOW_POP: 'Near the money with a low POP',
  TOO_MANY_GRADED_FAILS: 'Too many graded checks failed',
}

/** One reason in words, with the figure the engine attached (`OFF_CENTRE p=0.12 (...)`) after it. A code this page
 * does not know is shown as the engine wrote it. */
export function bandGateReasonText(reason: string) {
  const [code, ...rest] = reason.split(/\s+/)
  const words = BAND_GATE_WORDS[code]
  if (!words) return reason.replaceAll('_', ' ')
  return rest.length ? `${words} (${rest.join(' ')})` : words
}

/** `Iron Condor · 4 legs`, from the backend's `position_tag`. */
export function positionTagLabel(tag: StrategyPositionTag | null | undefined): string | null {
  if (!tag) return null
  return `${tag.label} · ${tag.legs} ${tag.legs === 1 ? 'leg' : 'legs'}`
}

/** What the workflow card prints for the stage. A finished workflow's last stage is not an activity in progress: it is
 * named "Final stage" and carries the stage's own status from the timeline, or none when the timeline does not list it. */
export function workflowStage(workflow: StrategyExecutionWorkflow | null | undefined, timeline: StrategyTimelineItem[]) {
  const stage = workflow?.current_stage
  if (!workflow || !stage) return {label: 'Current stage', value: 'Created', status: null as string | null}
  const value = stage.replaceAll('_', ' ')
  if (workflow.terminal && workflow.status === 'COMPLETED') {
    const own = timeline.find((item) => item.stage === stage)
    return {label: 'Final stage', value, status: own?.status ?? null}
  }
  return {label: 'Current stage', value, status: null as string | null}
}

export type ExitAuditFigures = Extract<StrategyExitAudit, {mark_loss: number}>

export function isAuditFigures(audit: StrategyExitAudit | null | undefined): audit is ExitAuditFigures {
  return Boolean(audit) && typeof (audit as {mark_loss?: unknown}).mark_loss === 'number'
}

const signed = (value: number, digits = 2) => `${value > 0 ? '+' : ''}${value.toFixed(digits)}`

/** One line for the grid: `HARD_STOP_LOSS · mark loss 5.35 · fill loss 4.55 · fills vs mark -0.80` (points). Null when there
 * is nothing recorded to say; an audit that could not be computed adds nothing here (the drawer says why). */
export function exitSummary(row: Pick<StrategyLedgerRow, 'exit_reason_codes' | 'exit_audit'> & {reason?: string}): string | null {
  const parts: string[] = []
  // A code the row's own reason text already is (or contains) is not repeated.
  const codes = (row.exit_reason_codes || []).filter((code) => !row.reason?.includes(code))
  if (codes.length) parts.push(codes.join(', '))
  if (isAuditFigures(row.exit_audit)) {
    parts.push(`mark loss ${row.exit_audit.mark_loss.toFixed(2)}`, `fill loss ${row.exit_audit.fill_loss.toFixed(2)}`, `fills vs mark ${signed(row.exit_audit.fill_vs_mark)}`)
  }
  return parts.length ? parts.join(' · ') : null
}

export const PRIOR_CLOSE_SOURCE_LABELS: Record<string, string> = {DAILY_BAR: 'daily bar', OFFICIAL_CLOSE: 'official close'}
