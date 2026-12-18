import {useCallback, useEffect, useRef, useState} from 'react'
import {useQuery} from '@tanstack/react-query'
import {ArrowRight, Sunrise, X} from 'lucide-react'
import {Link, useNavigate} from 'react-router-dom'
import {formatIst, formatIstDay} from '../intelligence/time'
import '../intelligence/intelligence.css'
import './insights.css'
import {insightQueries, type InsightContent, type Morning} from './data'
import {Disclaimer, FitChip, MarketRangeBar, Warnings, wholeMoney} from './parts'
import {AskButton} from '../assistant/Assistant'

const SEEN = 'finflock-morning-seen'
const CLOSED = 'finflock-morning-closed'
const remembered = (key: string) => { try { return localStorage.getItem(key) } catch { return null } }
const remember = (key: string, day: string) => { try { localStorage.setItem(key, day) } catch { /* storage is blocked: it is shown again next time */ } }

type Ready = Morning & InsightContent

/** Today's insight, or null: switched off, not made yet, a weekend, or still loading. */
function useToday(): Ready | null {
  const {data} = useQuery(insightQueries.morning())
  return data?.available && data.is_today && data.day ? data as Ready : null
}

/** Opens by itself the first time the terminal is used on a trading day. */
export function MorningPopup() {
  const morning = useToday()
  const navigate = useNavigate()
  const [seen, setSeen] = useState(() => remembered(SEEN))
  const action = useRef<HTMLButtonElement>(null)
  const day = morning?.day ?? ''
  const open = Boolean(day) && seen !== day
  const close = useCallback(() => {
    remember(SEEN, day)
    setSeen(day)
  }, [day])
  useEffect(() => {
    if (!open) return
    action.current?.focus()
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') close() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, close])
  if (!open || !morning) return null
  const running = morning.strategies.filter((s) => s.on).slice(0, 4)
  return <div className="dialog-layer" role="presentation" onClick={(event) => {
    // Outside the box, or a link inside it that leads to another page.
    if (event.target === event.currentTarget || (event.target as Element).closest('a')) close()
  }}>
    <section className="ins-popup" role="dialog" aria-modal="true" aria-labelledby="ins-popup-title">
      <header><Sunrise aria-hidden="true" /><div><span className="intel-muted">Good morning · {formatIstDay(day)} · ready since {formatIst(morning.built_at, false)}</span><h2 id="ins-popup-title">{morning.text.headline}</h2></div>
        <button type="button" className="icon-button" aria-label="Close morning insight" onClick={close}><X /></button></header>
      <div className="ins-popup-body">
        <section><h3>Needs attention</h3><Warnings items={morning.attention} limit={4} /></section>
        <section><h3>Market now</h3><p className="ins-lead">{morning.text.market}</p></section>
        <section><h3>Week ahead</h3><MarketRangeBar range={morning.week.range} /><p className="ins-lead">{morning.text.week}</p></section>
        {running.length > 0 && <section><h3>Our strategies this week</h3><ul className="ins-rows">{running.map((s) => <li key={s.id}><span>{s.name}</span><FitChip strategy={s} />
          <span className="intel-proof">{s.forecast.status === 'RANGE' ? `${wholeMoney(s.forecast.low, s.forecast.currency ?? 'INR')} to ${wholeMoney(s.forecast.high, s.forecast.currency ?? 'INR')}` : 'No amount yet'}</span></li>)}</ul></section>}
        {morning.ideas.length > 0 && <section><h3>Ideas</h3><ul className="ins-rows">{morning.ideas.map((idea) => <li key={idea.id}><span>{idea.title}</span></li>)}</ul></section>}
        <section><h3>Last trading day</h3><p className="ins-lead">{morning.text.yesterday}</p></section>
        {morning.house_rules && morning.house_rules.length > 0 && <section><h3>Our house rules</h3><ul className="ins-rules">{morning.house_rules.map((rule) => <li key={rule}>{rule}</li>)}</ul></section>}
      </div>
      <footer><Disclaimer /><AskButton question="Explain this morning's insight in more detail." onAsk={close} /><button type="button" className="button-secondary" onClick={close}>Close</button>
        <button ref={action} type="button" className="button-primary" onClick={() => { close(); navigate('/intelligence/insights') }}>See all insights<ArrowRight aria-hidden="true" /></button></footer>
    </section>
  </div>
}

/** The slim bar at the top of the Dashboard. Closed stays closed until the next trading day. */
export function MorningBar() {
  const morning = useToday()
  const [closed, setClosed] = useState(() => remembered(CLOSED))
  if (!morning || closed === morning.day) return null
  const serious = morning.attention.filter((item) => item.level === 'SERIOUS').length
  return <aside className="ins-bar" aria-label="Morning insight">
    <Sunrise aria-hidden="true" /><p>{morning.text.headline}</p>
    {serious > 0 && <Link to={morning.attention[0].link} className="intel-chip intel-chip-critical">{serious === 1 ? '1 thing needs' : `${serious} things need`} attention</Link>}
    <Link to="/intelligence/insights">See insights</Link>
    <button type="button" className="icon-button" aria-label="Close morning bar" onClick={() => { remember(CLOSED, morning.day); setClosed(morning.day) }}><X /></button>
  </aside>
}
