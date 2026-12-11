import {Fragment, Suspense, lazy} from 'react'
import {TriangleAlert} from 'lucide-react'
import {EmptyState, StatusBadge, TerminalPanel, formatMoney, formatNumber} from '../../components/ui'
import {finite, pctValue, signedMoney, signedNumber} from './format'
import {ReasonList, SourceLabel, StepList, VerdictChip} from './story'
import {Term} from './Term'
import {formatIst, istWallClock} from './time'
import type {GateCheck, NewsImpactItem, ReportBlock, ReportSection, SectionImportance, StatItem, VerdictBlock} from './types'
import './intelligence.css'

const PlotlyChart = lazy(() => import('../../components/charts/PlotlyChart'))

const BASIS: Record<string, string> = {MARK: 'marked at current prices', FILLS: 'from fills', ESTIMATED: 'estimated', EXPIRY: 'estimated at expiry'}

export function VerdictCard({block}: {block: VerdictBlock}) {
  const value = finite(block.result?.value)
  const currency = block.result?.currency || 'INR'
  const flags = (block.flags ?? []).filter(Boolean)
  return <article className="intel-verdict" aria-label="Verdict">
    <div className="intel-verdict-top">
      <div className={`intel-verdict-result ${value === null ? '' : value > 0 ? 'positive-text' : value < 0 ? 'negative-text' : ''}`}>
        {value === null ? 'Result not available' : signedMoney(value, currency)}
        {value !== null && <small>{[block.so_far ? 'so far' : '', block.result?.basis ? BASIS[block.result.basis] ?? block.result.basis.toLowerCase() : ''].filter(Boolean).join(' · ')}</small>}
      </div>
      {block.status && <StatusBadge status={block.status} />}
    </div>
    {block.subtitle && <p className="intel-muted">{block.subtitle}</p>}
    {block.headline && <p className="intel-headline">{block.headline}</p>}
    <div className="intel-verdict-meta">
      {(block.verdict || block.label) && <span>Verdict: <VerdictChip code={block.verdict} soFar={block.so_far} label={block.label} /></span>}
      <SourceLabel source={block.source} />
    </div>
    {flags.length > 0 && <ul className="intel-flags" aria-label="Warnings">{flags.map((flag) => <li key={flag}><TriangleAlert aria-hidden="true" /><span>{flag}</span></li>)}</ul>}
  </article>
}

function statValue(item: StatItem): string {
  if (item.value === null || item.value === undefined || item.value === '') return '—'
  switch (item.unit) {
    case 'INR': return finite(item.value) === null ? String(item.value) : formatMoney(Number(item.value), item.currency || 'INR')
    case '%': return pctValue(item.value, false, 1)
    case 'days': return finite(item.value) === null ? String(item.value) : `${formatNumber(Number(item.value), 1)} day${Number(item.value) === 1 ? '' : 's'}`
    case 'number': return formatNumber(Number(item.value), 2)
    default: return String(item.value)
  }
}

export function StatStrip({items}: {items?: StatItem[]}) {
  const stats = (items ?? []).filter((item) => item && item.label)
  if (!stats.length) return <p className="intel-muted">No numbers to show.</p>
  return <div className="intel-stat-strip">{stats.map((item) => {
    const trend = item.tone === 'positive' ? 'positive' : item.tone === 'negative' ? 'negative' : 'neutral'
    return <article key={item.label} className={`metric-card terminal-metric ${item.tone === 'warning' ? 'intel-stat-warning' : ''}`}>
      <div className="metric-card-label"><Term term={item.label}>{item.label}</Term></div>
      <div className={`metric-card-value metric-${trend}`}>{statValue(item)}</div>
      {item.hint && <div className="metric-card-helper">{item.hint}</div>}
    </article>
  })}</div>
}

const MARKER_SYMBOL: Record<string, string> = {entry: 'triangle-up', exit: 'square', alert: 'circle-open', news: 'diamond', peak: 'star', worst: 'triangle-down'}
const MARKER_NAME: Record<string, string> = {entry: 'Entry', exit: 'Exit', alert: 'Alert', news: 'News', peak: 'Peak', worst: 'Worst point'}

export function ChartSeries({block}: {block: Extract<ReportBlock, {type: 'chart_series'}>}) {
  const currency = block.currency || 'INR'
  const points = (block.points ?? []).map((p) => ({x: istWallClock(p.t), v: finite(p.v), t: p.t})).filter((p): p is {x: string; v: number; t: string} => p.x !== null && p.v !== null)
  const markers = (block.markers ?? []).filter((m) => m && m.t)
  if (points.length < 2) return <p className="intel-muted">Not enough points yet for a P&amp;L chart.</p>
  // A marker sits on the line at the last point at or before its time.
  const valueAt = (t: string) => {
    const time = new Date(t).getTime()
    let value = points[0].v
    for (const point of points) { if (new Date(point.t).getTime() <= time) value = point.v; else break }
    return value
  }
  const kinds = [...new Set(markers.map((m) => m.kind))]
  const traces = [
    {x: points.map((p) => p.x), y: points.map((p) => p.v), type: 'scatter', mode: 'lines', name: 'P&L', line: {color: '#4f8cff', width: 2},
      text: points.map((p) => `${formatIst(p.t)}: ${signedMoney(p.v, currency)}`), hoverinfo: 'text'},
    ...kinds.map((kind) => {
      const items = markers.filter((m) => m.kind === kind)
      return {x: items.map((m) => istWallClock(m.t)), y: items.map((m) => valueAt(m.t)), type: 'scatter', mode: 'markers', name: MARKER_NAME[kind] ?? kind,
        marker: {symbol: MARKER_SYMBOL[kind] ?? 'circle', size: 10, color: '#d7dee9', line: {color: '#121822', width: 2}},
        text: items.map((m) => `${MARKER_NAME[kind] ?? kind} · ${formatIst(m.t)}${m.label ? `: ${m.label}` : ''}`), hoverinfo: 'text'}
    }),
  ]
  return <figure className="intel-chart" aria-label={`P&L over time (${currency}, IST)`}>
    <Suspense fallback={<p className="intel-muted">Loading chart…</p>}>
      <PlotlyChart style={{height: 280}} data={traces} layout={{showlegend: kinds.length > 0, margin: {l: 64, r: 16, t: 30, b: 40}, yaxis: {title: {text: currency === 'INR' ? '₹' : currency}, zeroline: true}}} />
    </Suspense>
    {markers.length > 0 && <ul className="intel-chart-markers" aria-label="Chart markers">{markers.map((m, index) => <li key={index}><b>{MARKER_NAME[m.kind] ?? m.kind}</b> {formatIst(m.t)}{m.label ? ` · ${m.label}` : ''}</li>)}</ul>}
  </figure>
}

const TOPIC_LABEL: Record<string, string> = {RBI: 'RBI', INFLATION: 'Inflation', RATES: 'Rates', FII_FLOWS: 'FII flows', OIL: 'Oil', GEOPOLITICS: 'Geopolitics', COMPANY: 'Company', IPO: 'IPO', OTHER: 'Other'}

function NewsCard({item}: {item: NewsImpactItem}) {
  const reaction = item.reaction
  const available = reaction && reaction.label !== 'UNAVAILABLE' && finite(reaction.change_pct) !== null
  return <article className="intel-news-card">
    <div className="intel-news-meta">
      <span>{formatIst(item.published_at)}</span>
      {item.source && <span>{item.source.toUpperCase()}</span>}
      {item.topic && <span className="intel-chip intel-chip-neutral">{TOPIC_LABEL[item.topic] ?? item.topic}</span>}
      {item.relevance_source && <span title="Who decided this headline is relevant">{item.relevance_source === 'AI' ? 'relevance: AI' : 'relevance: rule'}</span>}
    </div>
    {item.title && <p className="intel-news-title">{item.title}</p>}
    {item.plain && <p className="intel-note">{item.plain}</p>}
    {reaction && <div className="intel-news-reaction">
      {available ? <>
        <span>{reaction.underlying ?? 'Index'} <span className={`mono ${Number(reaction.change_pct) > 0 ? 'positive-text' : Number(reaction.change_pct) < 0 ? 'negative-text' : ''}`}>{pctValue(reaction.change_pct, true)}</span> in {reaction.window_minutes ?? '?'} min</span>
        {finite(reaction.abnormal_pct) !== null && <span>beyond usual: <span className="mono">{pctValue(reaction.abnormal_pct, true)}</span></span>}
        {finite(reaction.baseline_n) !== null && <span><Term term="n">n</Term> = {reaction.baseline_n} comparison windows</span>}
        {reaction.paper_delayed && <span>delayed paper data</span>}
      </> : <span>Market reaction not available.</span>}
    </div>}
    {(item.trades ?? []).length > 0 && <ul className="intel-news-trades" aria-label="Trades during this window">
      {(item.trades ?? []).map((trade) => <li key={trade.episode_id}><span>{trade.strategy ?? `Trade #${trade.episode_id}`}</span><span className={`mono ${Number(trade.pnl_change) > 0 ? 'positive-text' : Number(trade.pnl_change) < 0 ? 'negative-text' : ''}`}>{signedMoney(trade.pnl_change, trade.currency)}</span></li>)}
    </ul>}
  </article>
}

export function NewsImpact({items}: {items?: NewsImpactItem[]}) {
  const news = (items ?? []).filter(Boolean)
  if (!news.length) return <p className="intel-muted">No relevant news in this window.</p>
  return <div className="intel-news">
    {news.map((item, index) => <NewsCard key={item.item_id ?? index} item={item} />)}
    <p className="intel-footnote">Shows timing, not proof of cause.</p>
  </div>
}

export function GateChecks({items}: {items?: GateCheck[]}) {
  const gates = (items ?? []).filter((gate) => gate && gate.name)
  if (!gates.length) return <p className="intel-muted">No entry checks recorded.</p>
  return <div className="intel-gates" role="list" aria-label="Entry checks">{gates.map((gate) => {
    const unknown = gate.passed === null || gate.passed === undefined
    const tone = unknown ? 'neutral' : gate.passed ? 'positive' : 'critical'
    return <div key={gate.key || gate.name} className="intel-gate" role="listitem">
      <span className="intel-gate-name"><Term term={gate.name}>{gate.name}</Term></span>
      <span className={`intel-chip intel-chip-${tone}`}>{unknown ? 'Not checked' : gate.passed ? 'Pass' : 'Fail'}</span>
      <span className="intel-gate-values">
        {formatNumber(finite(gate.value) ?? undefined, 2)} vs {formatNumber(finite(gate.threshold) ?? undefined, 2)}
        {finite(gate.margin) !== null && <> · <Term term="Margin">margin</Term> <span className={Number(gate.margin) < 0 ? 'negative-text' : 'positive-text'}>{signedNumber(gate.margin)}</span></>}
      </span>
      <span className="intel-tag" title={gate.enforced ? 'The engine blocks the trade when this fails' : 'Shown for information; the engine does not block on it'}>{gate.enforced ? 'enforced' : 'advisory only'}</span>
      {gate.plain && <p className="intel-gate-plain">{gate.plain}</p>}
    </div>
  })}</div>
}

export function Block({block}: {block: ReportBlock}) {
  if (!block || typeof block !== 'object') return null
  switch (block.type) {
    case 'text': return <p>{block.text}</p>
    case 'list': return <ul>{(block.items ?? []).map((item, index) => <li key={index}>{item}</li>)}</ul>
    case 'kv': return <dl className="detail-list">{(block.rows ?? []).map((row) => <div key={row.label}><dt>{row.label}</dt><dd>{row.value}</dd></div>)}</dl>
    case 'table':
      if (!block.rows?.length) return <EmptyState title="Nothing to show" />
      return <div className="data-table-wrap"><table className="data-table">
        <thead><tr>{block.columns.map((column) => <th key={column}>{column}</th>)}</tr></thead>
        <tbody>{block.rows.map((row, index) => <tr key={index}>{row.map((cell, cellIndex) => <td key={cellIndex}>{String(cell)}</td>)}</tr>)}</tbody>
      </table></div>
    case 'verdict': return <VerdictCard block={block} />
    case 'reasons': return <ReasonList items={block.items} title={block.title} />
    case 'stat_strip': return <StatStrip items={block.items} />
    case 'chart_series': return <ChartSeries block={block} />
    case 'news_impact': return <NewsImpact items={block.items} />
    case 'gate_checks': return <GateChecks items={block.items} />
    case 'steps': return <StepList items={block.items} />
    default: return null  // unknown block types from a newer backend are skipped, never fatal
  }
}

const RANK: Record<SectionImportance, number> = {primary: 0, secondary: 1, technical: 2}

/** Primary sections first, then secondary, then technical; the backend's order is kept inside each group. */
export function orderSections(sections: ReportSection[]): ReportSection[] {
  if (!sections.some((section) => section.importance)) return sections
  return sections.map((section, index) => ({section, index}))
    .sort((a, b) => (RANK[a.section.importance ?? 'secondary'] ?? 1) - (RANK[b.section.importance ?? 'secondary'] ?? 1) || a.index - b.index)
    .map((item) => item.section)
}

/** How a section is shown: primary is always open, secondary is open and foldable, technical is folded. `default_open` wins when given. */
export function sectionDisplay(section: ReportSection): {collapsible: boolean; defaultOpen: boolean} {
  if (section.importance === 'primary') return {collapsible: section.default_open === false, defaultOpen: section.default_open ?? true}
  if (section.importance === 'technical') return {collapsible: true, defaultOpen: section.default_open ?? false}
  return {collapsible: true, defaultOpen: section.default_open ?? true}
}

export function ReportSections({sections, idPrefix = 'intelligence-report'}: {sections: ReportSection[]; idPrefix?: string}) {
  const ordered = orderSections(sections ?? [])
  const firstTechnical = ordered.findIndex((section) => section.importance === 'technical')
  return <>{ordered.map((section, index) => {
    const display = sectionDisplay(section)
    return <Fragment key={section.id}>
      {index === firstTechnical && index > 0 && <h2 className="intel-technical-divider">Technical details</h2>}
      <TerminalPanel id={`${idPrefix}-${section.id}`} title={section.title} collapsible={display.collapsible} defaultOpen={display.defaultOpen}
        className={section.importance === 'primary' ? 'intel-section-primary' : ''}>
        {(section.blocks ?? []).map((block, blockIndex) => <div key={blockIndex} className="intel-block"><Block block={block} /></div>)}
      </TerminalPanel>
    </Fragment>
  })}</>
}
