import {Check, CircleAlert, Info, X} from 'lucide-react'
import type {StatusTone} from '../../components/ui'
import {signedMoney} from './format'
import type {ReasonDirection, StoryReason, TradeExplain} from './types'
import './intelligence.css'

const VERDICTS: Record<string, {label: string; tone: StatusTone; meaning: string}> = {
  GOOD_TRADE: {label: 'Good trade', tone: 'positive', meaning: 'A sound decision with a good result.'},
  LUCKY_WIN: {label: 'Lucky win', tone: 'warning', meaning: 'A weak decision that happened to make money. Don\'t repeat it.'},
  UNLUCKY_LOSS: {label: 'Unlucky loss', tone: 'info', meaning: 'A sound decision that lost money. Usually fine to repeat.'},
  BAD_TRADE: {label: 'Bad trade', tone: 'critical', meaning: 'A weak decision with a bad result.'},
  NOT_ENOUGH_INFO: {label: 'Not enough info', tone: 'neutral', meaning: 'The data doesn\'t support a judgement.'},
}

/** Plain label and tone for a verdict code; unknown codes fall back to the backend's label. */
export function verdictInfo(code?: string | null, soFar = false, fallbackLabel?: string | null) {
  const known = code ? VERDICTS[code.toUpperCase()] : undefined
  if (!known) return {label: fallbackLabel || (code ? code.replaceAll('_', ' ').toLowerCase() : 'Not enough info'), tone: 'neutral' as StatusTone, meaning: ''}
  return {...known, label: soFar && code !== 'NOT_ENOUGH_INFO' ? `${known.label} so far` : known.label}
}

export function VerdictChip({code, soFar = false, label}: {code?: string | null; soFar?: boolean; label?: string | null}) {
  if (!code && !label) return null
  const info = verdictInfo(code, soFar, label)
  return <span className={`intel-chip intel-chip-${info.tone}`} title={info.meaning || undefined} data-verdict={code ?? ''}>{info.label}</span>
}

/** Provenance of a sentence: checked AI text versus the deterministic template. */
export function SourceLabel({source}: {source?: string | null}) {
  if (!source) return null
  const ai = source.toUpperCase() === 'AI'
  return <span className={`intel-source ${ai ? 'intel-source-ai' : ''}`}>{ai ? 'AI-written · checked' : 'Auto-summary'}</span>
}

const DIRECTION: Record<ReasonDirection, {label: string; Icon: typeof Check; className: string}> = {
  helped: {label: 'Helped', Icon: Check, className: 'intel-reason-helped'},
  hurt: {label: 'Hurt', Icon: X, className: 'intel-reason-hurt'},
  neutral: {label: 'Note', Icon: CircleAlert, className: 'intel-reason-neutral'},
  data: {label: 'Data', Icon: Info, className: 'intel-reason-data'},
}

export const reasonText = (reason: StoryReason) => reason.text ?? reason.plain ?? ''

export function ReasonList({items, title}: {items?: StoryReason[] | null; title?: string}) {
  const reasons = (items ?? []).filter((reason) => reasonText(reason))
  if (!reasons.length) return <p className="intel-muted">No reasons recorded.</p>
  return <div className="intel-reasons">
    {title && <h3 className="intel-subheading">{title}</h3>}
    <ul>{reasons.map((reason, index) => {
      const direction = DIRECTION[reason.direction] ?? DIRECTION.neutral
      const hasImpact = reason.impact !== null && reason.impact !== undefined && Number.isFinite(Number(reason.impact))
      const approx = reason.confidence === 'approx' || reason.confidence === 'low'
      return <li key={`${reason.code ?? 'r'}-${index}`} className={`intel-reason ${direction.className}`} data-direction={reason.direction}>
        <direction.Icon className="intel-reason-icon" aria-hidden="true" strokeWidth={2.25} />
        <span className="intel-sr">{direction.label}: </span>
        <span className="intel-reason-text">{reasonText(reason)}</span>
        <span className="intel-reason-impact">
          {hasImpact && <span className={`mono ${Number(reason.impact) > 0 ? 'positive-text' : Number(reason.impact) < 0 ? 'negative-text' : ''}`}>{signedMoney(reason.impact, reason.currency)}</span>}
          {hasImpact && approx && <span className="intel-tag" title={reason.confidence === 'low' ? 'Low confidence estimate' : 'Approximate estimate'}>approx.</span>}
        </span>
      </li>
    })}</ul>
  </div>
}

export function StepList({items}: {items?: string[] | null}) {
  const steps = (items ?? []).filter(Boolean)
  if (!steps.length) return null
  return <ol className="intel-steps">{steps.map((step, index) => <li key={index}><span className="intel-step-number" aria-hidden="true">{index + 1}</span><span>{step}</span></li>)}</ol>
}

/** The AI (or template) explanation of a trade: headline, verdict, why, next time and the analyst note. */
export function ExplainView({explain, soFar = false, show = 'all'}: {explain?: TradeExplain | null; soFar?: boolean; show?: 'all' | 'rest'}) {
  if (!explain || typeof explain !== 'object') return null
  const why = (explain.why ?? []).map((item): StoryReason => ({direction: item.direction ?? 'neutral', text: item.text, code: item.reason_code}))
  const nextTime = explain.next_time ?? []
  if (!explain.headline && !why.length && !nextTime.length && !explain.analyst_note) return null
  return <div className="intel-explain" aria-label="Explanation">
    {show === 'all' && <>
      <div className="intel-explain-meta"><VerdictChip code={explain.verdict} soFar={soFar} /><SourceLabel source={explain.source} /></div>
      {explain.headline && <p className="intel-headline">{explain.headline}</p>}
      {why.length > 0 && <ReasonList items={why} title="Why" />}
    </>}
    {nextTime.length > 0 && <div><h3 className="intel-subheading">Next time</h3><StepList items={nextTime} /></div>}
    {explain.analyst_note && <p className="intel-note">{explain.analyst_note}</p>}
  </div>
}
