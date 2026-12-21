import {AlertTriangle, CheckCircle2, ChevronRight, Info} from 'lucide-react'
import {Link} from 'react-router-dom'
import {signedMoney} from '../intelligence/format'
import type {Forecast, MarketRange, StrategyOutlook, Warning} from './data'

const whole = (value: number) => value.toLocaleString('en-IN', {maximumFractionDigits: 0})
export const wholeMoney = (value: number | null | undefined, currency = 'INR') => (value === null || value === undefined ? '—' : signedMoney(Math.round(value), currency).replace(/\.00$/, ''))
export const CONFIDENCE = {LOW: 'Low confidence', MEDIUM: 'Medium confidence', HIGH: 'High confidence'} as const

interface RangeBarProps {low: number; middle: number; high: number; zero?: boolean; mark?: number; format: (value: number) => string; label: string}

/** Low, middle and high on one line. `zero` draws the line between profit and loss; `mark` a reference such as the last close. */
export function RangeBar({low, middle, high, zero = false, mark, format, label}: RangeBarProps) {
  const points = [low, high, ...(zero ? [0] : []), ...(mark === undefined ? [] : [mark])]
  const start = Math.min(...points)
  const width = Math.max(...points) - start || 1
  const at = (value: number) => `${4 + ((value - start) / width) * 92}%`
  return <figure className="ins-range" aria-label={`${label}: low ${format(low)}, middle ${format(middle)}, high ${format(high)}`}>
    <div className="ins-range-track" aria-hidden="true">
      {zero && <i className="ins-range-zero" style={{left: at(0)}} />}
      <span className="ins-range-fill" style={{left: at(low), right: `calc(100% - ${at(high)})`}} />
      {mark !== undefined && <i className="ins-range-mark" style={{left: at(mark)}} title={`Last close ${format(mark)}`} />}
      <b style={{left: at(middle)}} />
    </div>
    <figcaption aria-hidden="true"><span><small>Low</small>{format(low)}</span><span><small>Middle</small>{format(middle)}</span><span><small>High</small>{format(high)}</span></figcaption>
  </figure>
}

export function MarketRangeBar({range, label = 'NIFTY in five trading days'}: {range: MarketRange; label?: string}) {
  if (range.status !== 'RANGE') return <p className="intel-muted">Not enough market history for a range yet.</p>
  return <RangeBar label={label} low={range.low!} middle={range.middle!} high={range.high!} mark={range.last_close} format={whole} />
}

/** One strategy's rough week, or why there is none. Never shows an amount the data cannot carry. */
export function ForecastRange({forecast, name}: {forecast: Forecast; name: string}) {
  if (forecast.status !== 'RANGE') {
    return <p className="intel-muted">{forecast.needed ? `No amount yet: ${forecast.trades ?? 0} of the ${forecast.needed} trades needed.` : 'No forecast yet.'}</p>
  }
  if (forecast.low === 0 && forecast.high === 0) return <p className="intel-muted">In most past weeks it finished no trade, so a week without a result is the most likely one.</p>
  return <RangeBar label={`${name}, next five trading days`} low={forecast.low!} middle={forecast.middle!} high={forecast.high!} zero format={(value) => wholeMoney(value, forecast.currency ?? 'INR')} />
}

const FIT_TONE = {SUITS: 'positive', DOES_NOT_SUIT: 'critical', NOT_SURE: 'neutral'} as const
export function FitChip({strategy}: {strategy: StrategyOutlook}) {
  return <span className={`intel-chip intel-chip-${strategy.fit ? FIT_TONE[strategy.fit] : 'neutral'}`}>{strategy.fit_text}</span>
}

export function Warnings({items, limit = 5}: {items: Warning[]; limit?: number}) {
  if (!items.length) return <p className="ins-clear"><CheckCircle2 aria-hidden="true" />Nothing needs your attention.</p>
  return <ul className="ins-warnings">
    {items.slice(0, limit).map((item) => <li key={item.text} className={item.level === 'SERIOUS' ? 'ins-serious' : ''}>
      <Link to={item.link}>{item.level === 'SERIOUS' ? <AlertTriangle aria-label="Important" /> : <Info aria-hidden="true" />}<span>{item.text}</span><ChevronRight aria-hidden="true" /></Link>
    </li>)}
    {items.length > limit && <li className="intel-muted">and {items.length - limit} more</li>}
  </ul>
}

export function Disclaimer() {
  return <p className="ins-disclaimer">Internal research. Not investment advice.</p>
}
