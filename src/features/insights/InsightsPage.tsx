import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {ArrowRight, Check, Lock, LockOpen} from 'lucide-react'
import {Link, useNavigate} from 'react-router-dom'
import {EmptyState, ErrorState, PageHeader, Skeleton} from '../../components/ui'
import {AskButton} from '../assistant/Assistant'
import {IntelligenceTabs} from '../intelligence/IntelligenceTabs'
import {pct, pctValue, toneOf} from '../intelligence/format'
import {formatIst, formatIstDay, todayIst} from '../intelligence/time'
import '../intelligence/intelligence.css'
import './insights.css'
import {INSIGHTS_KEY, decideIdea, insightQueries, switchedOff, type Condition, type Idea, type Insights, type MarketPicture, type StrategyOutlook, type TrackCount} from './data'
import {CONFIDENCE, Disclaimer, FitChip, ForecastRange, MarketRangeBar, Warnings, wholeMoney} from './parts'

const plural = (count: number, word: string) => `${count.toLocaleString('en-IN')} ${word}${count === 1 ? '' : 's'}`

function Market({market, text}: {market: MarketPicture; text: string}) {
  const n = market.numbers ?? {}
  const stats: [string, string, string?][] = [
    ['NIFTY close', market.close?.toLocaleString('en-IN', {maximumFractionDigits: 0}) ?? '—'],
    ['Change', pctValue(market.change_pct, true), toneOf(market.change_pct)],
    ['Option prices', n.iv_rank === undefined ? '—' : n.iv_rank >= 60 ? 'Expensive' : n.iv_rank <= 30 ? 'Cheap' : 'Normal'],
    ['Usual daily move', n.expected_move_one_day_pct === undefined ? '—' : `±${pctValue(n.expected_move_one_day_pct)}`],
  ]
  return <section className="ins-card" aria-labelledby="ins-market">
    <header><h2 id="ins-market">Market picture</h2>{market.type && <span className="intel-chip intel-chip-info">{market.type}</span>}</header>
    <p className="ins-lead">{text}</p>
    <AskButton question="What does the market look like now, and what changed since yesterday?" />
    {market.available && <dl className="ins-stats">{stats.map(([label, value, tone]) => <div key={label}><dt>{label}</dt><dd className={tone}>{value}</dd></div>)}</dl>}
  </section>
}

function Week({data}: {data: Insights}) {
  const {range, events} = data.week
  return <section className="ins-card" aria-labelledby="ins-week">
    <header><h2 id="ins-week">Today and the week ahead</h2><span className="intel-muted">NIFTY, from its own past moves</span></header>
    {data.today && <>
      <h3 className="ins-sub">Today</h3>
      <MarketRangeBar range={data.today.range} label="NIFTY at today's close" />
      <p className="ins-lead">{data.today.text}</p>
      <AskButton question="Where could NIFTY close today, and how sure is that?" />
    </>}
    <h3 className="ins-sub">Next 5 trading days</h3>
    <MarketRangeBar range={range} />
    <p className="ins-lead">{data.text.week}</p>
    <AskButton question="What could NIFTY do over the next five trading days, and which events matter?" />
    {events.length > 0 && <ul className="ins-events">{events.slice(0, 4).map((event) => <li key={`${event.at}${event.event}`}><time dateTime={event.at}>{formatIst(event.at)}</time><span>{event.event}</span></li>)}</ul>}
  </section>
}

function StrategyCard({item}: {item: StrategyOutlook}) {
  const {forecast, fit_evidence: proof} = item
  const currency = forecast.currency ?? 'INR'
  return <article className="ins-card">
    <header><div><h3><Link to={item.link}>{item.name}</Link></h3><span className="intel-muted">{item.type} · {item.mode} · {item.on ? 'running' : 'off'}</span></div><FitChip strategy={item} /></header>
    <ForecastRange forecast={forecast} name={item.name} />
    {forecast.status === 'RANGE' && <p className="ins-facts">{forecast.confidence && <span>{CONFIDENCE[forecast.confidence]}</span>}{typeof forecast.chance_positive === 'number' && <span>Profit in {pct(forecast.chance_positive)} of past weeks</span>}</p>}
    <details className="intel-fold"><summary>Why?</summary>
      <ul className="ins-why">
        {proof ? <li>In this kind of market: {plural(proof.trades, 'replayed trade')} over {plural(proof.weeks, 'week')}, {pct(proof.win_rate)} won, average {pctValue(proof.average_return * 100, true, 1)} of the amount at risk.</li>
          : <li>We have no replays of this strategy in this kind of market.</li>}
        {forecast.status === 'RANGE' && <li>{forecast.source === 'REPLAY' ? `The range comes from ${plural(forecast.replay_trades ?? 0, 'replayed trade')}; ${plural(forecast.real_trades ?? 0, 'real trade')} so far.` : `The range comes from ${plural(forecast.trades ?? 0, 'finished trade')} of this strategy.`} In 8 of 10 past weeks the result was inside it, after charges{forecast.lots ? `, for ${plural(forecast.lots, 'lot')}` : ''}.</li>}
        {typeof forecast.largest_loss === 'number' && <li>The most one trade can lose is about {wholeMoney(-forecast.largest_loss, currency)}.</li>}
        {Array.isArray(forecast.differs) && forecast.differs.length > 0 && <li>The replay is not identical to this strategy. Different: {forecast.differs.join(', ')}.</li>}
      </ul>
    </details>
    <AskButton question={`What could ${item.name} make over the next week, and does it suit this market?`} context={{strategy: item.id}} />
  </article>
}

const ACTION: Record<Idea['kind'], string> = {CREATE: 'Set it up', REVIEW: 'Open strategy', DECAY: 'See the trades', SETTING: 'See why'}

function IdeaCard({idea}: {idea: Idea}) {
  const client = useQueryClient()
  const navigate = useNavigate()
  const decide = useMutation({mutationFn: decideIdea, onSuccess: () => client.invalidateQueries({queryKey: INSIGHTS_KEY})})
  const open = () => {
    if (idea.status === 'NEW') decide.mutate({id: idea.id, status: 'FOLLOWED'})
    navigate(idea.link)
  }
  return <article className={`ins-card ${idea.status === 'DISMISSED' ? 'ins-dismissed' : ''}`}>
    <header><h3>{idea.title}</h3>{idea.status !== 'NEW' && <span className="intel-chip intel-chip-neutral">{idea.status === 'FOLLOWED' ? 'Opened' : 'Not for us'}</span>}</header>
    <p className="ins-lead">{idea.why}</p>
    <p className="ins-risk"><strong>Keep in mind:</strong> {idea.risk}</p>
    <footer>{idea.link && <button type="button" className="button-primary" onClick={open}>{ACTION[idea.kind]}<ArrowRight aria-hidden="true" /></button>}
      {idea.status === 'NEW' && <button type="button" className="button-secondary" disabled={decide.isPending} onClick={() => decide.mutate({id: idea.id, status: 'DISMISSED'})}>Not for us</button>}</footer>
    {decide.isError && <p className="inline-note" role="alert">Could not save that: {decide.error.message}</p>}
  </article>
}

function RecordLine({label, record}: {label: string; record: TrackCount}) {
  return <div><dt>{label}</dt><dd>{record.forecasts ? `${record.right} of ${record.forecasts} right` : 'None finished yet'}</dd></div>
}

function TrackRecord({data}: {data: Insights['track_record']}) {
  return <section className="ins-card" aria-labelledby="ins-record">
    <header><h2 id="ins-record">Our track record</h2></header>
    <p className="ins-lead">Every forecast is saved before the market opens and checked once its five days are over. About 8 of 10 should be right.</p>
    <dl className="ins-stats"><RecordLine label="NIFTY range" record={data.market} /><RecordLine label="Strategy ranges" record={data.strategies} />
      {data.ideas && <div><dt>Ideas</dt><dd>{data.ideas.scored ? `${data.ideas.worked} of ${data.ideas.scored} would have worked` : data.ideas.ideas ? `${data.ideas.waiting} waiting for their ${data.ideas.after_days} days` : 'None yet'}</dd></div>}</dl>
  </section>
}

const progressText = (c: Condition) => {
  if (c.key === 'exam') return c.passed ? 'Passed' : c.exam_weeks ? `Not yet, tested on ${plural(c.exam_weeks, 'week')}` : 'Not tested yet'
  const have = `${(c.have ?? 0).toLocaleString('en-IN')} of ${(c.need ?? 0).toLocaleString('en-IN')}`
  return c.weeks_needed ? `${have}, over ${c.weeks ?? 0} of ${c.weeks_needed} weeks` : have
}

function Learning({data}: {data: Insights['learning']}) {
  const done = data.conditions.filter((c) => c.passed).length
  return <section className="ins-card" aria-labelledby="ins-learning">
    <header><h2 id="ins-learning">{data.unlocked ? 'Advanced predictions are on' : 'Advanced predictions are learning'}</h2>{data.unlocked ? <LockOpen aria-hidden="true" /> : <Lock aria-hidden="true" />}</header>
    <p className="ins-lead">{data.unlocked ? 'The learning engine passed every check. It only improves the ranges; it never places, sizes or stops a trade.' : `They switch on by themselves once all five checks are passed (${done} of 5 now). Until then you see the simpler method.`}</p>
    <ul className="ins-conditions">{data.conditions.map((c) => {
      const share = c.key === 'exam' ? Number(c.passed) : Math.min(1, (c.have ?? 0) / (c.need || 1))
      return <li key={c.key} className={c.passed ? 'ins-passed' : ''}><span>{c.passed && <Check aria-label="Passed" />}{c.label}</span><span>{progressText(c)}</span><div className="intel-bar" aria-hidden="true"><span style={{width: `${share * 100}%`}} /></div></li>
    })}</ul>
  </section>
}

function Content({data}: {data: Insights}) {
  const running = data.strategies.filter((s) => s.on)
  const shown = running.length ? running : data.strategies
  const oldIdeas = data.ideas.length > 0 && data.ideas[0].day !== todayIst()
  return <div className="ins-page">
    <section className="ins-hero" aria-label="Today in one sentence">
      <div><span className="intel-muted">{formatIstDay(data.day)}</span><p className="ins-headline">{data.text.headline}</p><p className="ins-lead">{data.text.yesterday}</p><Disclaimer /><AskButton question="What needs my attention today?" /></div>
      <div><h2>Needs attention</h2><Warnings items={data.attention} />
        {data.house_rules && data.house_rules.length > 0 && <><h2>Our house rules</h2><ul className="ins-rules">{data.house_rules.map((rule) => <li key={rule}>{rule}</li>)}</ul></>}</div>
    </section>
    <div className="ins-two"><Market market={data.market} text={data.text.market} /><Week data={data} /></div>
    <section aria-labelledby="ins-strategies"><h2 id="ins-strategies" className="ins-title">Our strategies this week</h2>
      {shown.length ? <div className="ins-grid">{shown.map((item) => <StrategyCard key={item.id} item={item} />)}</div>
        : <EmptyState title="No strategies yet" description="Create one and its outlook appears here." action={<Link to="/strategies/new">Create a strategy</Link>} />}
    </section>
    <section aria-labelledby="ins-ideas"><h2 id="ins-ideas" className="ins-title">Ideas{oldIdeas && <small>from {formatIstDay(data.ideas[0].day)}</small>}</h2>
      {data.ideas.length ? <div className="ins-grid">{data.ideas.map((idea) => <IdeaCard key={idea.id} idea={idea} />)}</div>
        : <p className="ins-lead">No idea today. One appears only when past trades support it.</p>}
    </section>
    <div className="ins-two"><TrackRecord data={data.track_record} /><Learning data={data.learning} /></div>
  </div>
}

export function InsightsPage() {
  const query = useQuery(insightQueries.insights())
  return <>
    <PageHeader eyebrow="Intelligence / Insights" title="Insights" description="What matters today, in plain words, with the proof behind it." />
    <IntelligenceTabs />
    {query.isLoading && <Skeleton lines={8} height={420} />}
    {query.isError && !query.data && (switchedOff(query.error)
      ? <EmptyState title="Insights are switched off on this server" description="The other Intelligence pages still work." action={<Link to="/intelligence/sessions">Go to Today</Link>} />
      : <ErrorState title="Could not load the insights" error={query.error} onRetry={() => void query.refetch()} />)}
    {query.data && <Content data={query.data} />}
  </>
}
