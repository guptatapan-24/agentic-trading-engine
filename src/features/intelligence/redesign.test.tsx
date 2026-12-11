import type {ReactNode} from 'react'
import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, describe, expect, test, vi} from 'vitest'
import {Block, ReportSections, orderSections, sectionDisplay} from './ReportBlocks'
import {LearningPage, ProofLine} from './LearningPage'
import {isAlertActive} from './LivePage'
import {ExplainView, verdictInfo} from './story'
import {Term} from './Term'
import {GLOSSARY, findTerm} from './glossary'
import {formatIst, formatIstDay, istWallClock, todayIst} from './time'
import type {IntelligenceLesson, ReportBlock, ReportSection} from './types'

function wrap(node: ReactNode) {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  return render(<QueryClientProvider client={client}><MemoryRouter>{node}</MemoryRouter></QueryClientProvider>)
}

afterEach(() => vi.unstubAllGlobals())

describe('IST formatting', () => {
  test('formats UTC instants in IST as "8 Dec, 10:21 AM"', () => {
    expect(formatIst('2026-12-08T04:51:00Z')).toBe('8 Dec, 10:21 AM')
    expect(formatIst('2026-12-08T04:51:00.123456+00:00', false)).toBe('10:21 AM')
    expect(formatIst('2026-12-11T13:00:00Z')).toBe('11 Dec, 6:30 PM')
    expect(formatIst(null)).toBe('—')
    expect(formatIst('not a date')).toBe('not a date')
  })

  test('today is the IST calendar date, not the UTC one', () => {
    // 20:00 UTC on 10 Dec is already 01:30 on 11 Dec in India; toISOString would say the 10th.
    expect(todayIst(new Date('2026-12-10T20:00:00Z'))).toBe('2026-12-11')
    expect(todayIst(new Date('2026-12-10T10:00:00Z'))).toBe('2026-12-10')
    expect(formatIstDay('2026-12-11')).toBe('Fri 11 Dec 2026')
    expect(istWallClock('2026-12-11T07:55:00+00:00')).toBe('2026-12-11 13:25:00')
  })
})

describe('verdicts', () => {
  test('maps every verdict code to its plain label and tone', () => {
    expect(verdictInfo('GOOD_TRADE')).toMatchObject({label: 'Good trade', tone: 'positive'})
    expect(verdictInfo('LUCKY_WIN')).toMatchObject({label: 'Lucky win', tone: 'warning'})
    expect(verdictInfo('UNLUCKY_LOSS')).toMatchObject({label: 'Unlucky loss', tone: 'info'})
    expect(verdictInfo('BAD_TRADE')).toMatchObject({label: 'Bad trade', tone: 'critical'})
    expect(verdictInfo('NOT_ENOUGH_INFO')).toMatchObject({label: 'Not enough info', tone: 'neutral'})
    expect(verdictInfo('LUCKY_WIN', true).label).toBe('Lucky win so far')
    expect(verdictInfo('NOT_ENOUGH_INFO', true).label).toBe('Not enough info')
    expect(verdictInfo('SOMETHING_NEW', false, 'Backend label').label).toBe('Backend label')
  })

  test('the explanation shows headline, verdict, why, next time and the source label', () => {
    render(<ExplainView explain={{headline: 'Profitable so far from time decay.', verdict: 'LUCKY_WIN', source: 'AI', why: [{text: 'Time decay helped', direction: 'helped'}], next_time: ['Skip NO TRADE setups'], analyst_note: 'Entered against the model.'}} />)
    expect(screen.getByText('Profitable so far from time decay.')).toBeInTheDocument()
    expect(screen.getByText('Lucky win')).toBeInTheDocument()
    expect(screen.getByText('AI-written · checked')).toBeInTheDocument()
    expect(screen.getByText('Time decay helped')).toBeInTheDocument()
    expect(screen.getByText('Skip NO TRADE setups')).toBeInTheDocument()
    expect(screen.getByText('Entered against the model.')).toBeInTheDocument()
  })
})

describe('glossary', () => {
  test('finds the term a label refers to', () => {
    expect(findTerm('Entry score (RPS)')).toBe('RPS')
    expect(findTerm('Trade quality (TQS)')).toBe('TQS')
    expect(findTerm('Chance of profit')).toBe('POP')
    expect(findTerm('IV/RV')).toBe('IV/RV')
    expect(findTerm('Days left')).toBe('DTE')
    expect(findTerm('n')).toBe('n')
    expect(findTerm('Something unrelated')).toBeNull()
    for (const term of ['RPS', 'TQS', 'IV score', 'IV rank', 'IV percentile', 'POP', 'Brier score', 'q-value', 'Posterior', 'CUSUM', 'Bootstrap interval', 'n', 'Giveback', 'Soft exit', 'DTE', 'Slippage']) expect(GLOSSARY[term]).toBeTruthy()
  })

  test('a known term gets a tooltip with its meaning; an unknown one is plain text', () => {
    render(<><Term term="POP">Chance of profit</Term><Term term="Unknown thing" /></>)
    const term = screen.getByText('Chance of profit')
    expect(term).toHaveAttribute('data-term', 'POP')
    expect(term).toHaveAttribute('aria-label', GLOSSARY.POP)
    expect(screen.getByText('Unknown thing').closest('[data-term]')).toBeNull()
  })
})

describe('block renderers', () => {
  test('verdict: big signed ₹ result, status, headline, verdict chip, source and warnings', () => {
    wrap(<Block block={{type: 'verdict', verdict: 'LUCKY_WIN', label: 'Lucky win so far', headline: 'In profit mainly from time decay.', so_far: true, source: 'AI',
      result: {value: 2156.74, currency: 'INR', basis: 'MARK'}, status: 'OPEN', flags: ['Incomplete: 3 of 4 legs filled'], subtitle: 'TEST · Iron Condor · NIFTY50 · PAPER'}} />)
    expect(screen.getByText('+₹2,156.74')).toHaveClass('positive-text')
    expect(screen.getByText(/so far · marked at current prices/)).toBeInTheDocument()
    expect(screen.getByText('In profit mainly from time decay.')).toBeInTheDocument()
    expect(screen.getByText('Lucky win so far')).toHaveAttribute('data-verdict', 'LUCKY_WIN')
    expect(screen.getByText('AI-written · checked')).toBeInTheDocument()
    expect(screen.getByText('Incomplete: 3 of 4 legs filled')).toBeInTheDocument()
    expect(screen.getByText('OPEN')).toBeInTheDocument()
  })

  test('verdict: template source, a loss in red, and no crash when fields are missing', () => {
    const {unmount} = wrap(<Block block={{type: 'verdict', verdict: 'BAD_TRADE', source: 'TEMPLATE', result: {value: -2188.51, currency: 'INR'}}} />)
    expect(screen.getByText('-₹2,188.51')).toHaveClass('negative-text')
    expect(screen.getByText('Auto-summary')).toBeInTheDocument()
    expect(screen.getByText('Bad trade')).toBeInTheDocument()
    unmount()
    wrap(<Block block={{type: 'verdict'} as ReportBlock} />)
    expect(screen.getByText('Result not available')).toBeInTheDocument()
  })

  test('reasons: helped / hurt / neutral with ₹ impact and an approx. tag', () => {
    wrap(<Block block={{type: 'reasons', title: 'Why', items: [
      {direction: 'helped', text: 'Time decay added about ₹1,900.', impact: 1900.12, currency: 'INR', confidence: 'approx', code: 'TIME_DECAY'},
      {direction: 'hurt', text: 'Short put never filled.', impact: null, currency: 'INR', confidence: 'high', code: 'INCOMPLETE_STRUCTURE'},
      {direction: 'neutral', text: 'NIFTY came within 0.3% of the call.', code: 'PRICE_NEAR_SHORT_STRIKE'},
    ]}} />)
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[0]).toHaveAttribute('data-direction', 'helped')
    expect(within(items[0]).getByText('Helped:')).toBeInTheDocument()
    expect(within(items[0]).getByText('+₹1,900.12')).toBeInTheDocument()
    expect(within(items[0]).getByText('approx.')).toBeInTheDocument()
    expect(within(items[1]).getByText('Hurt:')).toBeInTheDocument()
    expect(within(items[1]).queryByText('approx.')).toBeNull()
    expect(within(items[2]).getByText('Note:')).toBeInTheDocument()
  })

  test('reasons: missing items falls back to a quiet message', () => {
    wrap(<Block block={{type: 'reasons'}} />)
    expect(screen.getByText('No reasons recorded.')).toBeInTheDocument()
  })

  test('stat_strip: money, %, days and text, with glossary tooltips on labels', () => {
    wrap(<Block block={{type: 'stat_strip', items: [
      {label: 'P&L now', value: 2156.74, unit: 'INR', currency: 'INR', tone: 'positive'},
      {label: 'Chance of profit', value: 22, unit: '%', tone: 'neutral', hint: 'at entry'},
      {label: 'Days left', value: 4, unit: 'days'},
      {label: 'Band', value: 'NO TRADE', unit: 'text', tone: 'warning'},
      {label: 'Missing', value: null, unit: 'INR'},
    ]}} />)
    expect(screen.getByText('₹2,156.74')).toHaveClass('metric-positive')
    expect(screen.getByText('22%')).toBeInTheDocument()
    expect(screen.getByText('at entry')).toBeInTheDocument()
    expect(screen.getByText('4 days')).toBeInTheDocument()
    expect(screen.getByText('NO TRADE')).toBeInTheDocument()
    expect(screen.getByText('—')).toBeInTheDocument()
    expect(screen.getByText('Chance of profit')).toHaveAttribute('data-term', 'POP')
    expect(screen.getByText('Days left')).toHaveAttribute('data-term', 'DTE')
  })

  test('stat_strip: no items falls back', () => {
    wrap(<Block block={{type: 'stat_strip', items: []}} />)
    expect(screen.getByText('No numbers to show.')).toBeInTheDocument()
  })

  test('chart_series: draws the P&L line with markers listed in IST', async () => {
    wrap(<Block block={{type: 'chart_series', unit: 'INR', currency: 'INR', points: [{t: '2026-12-08T04:00:00Z', v: 0}, {t: '2026-12-08T04:51:00Z', v: -2188.51}, {t: '2026-12-11T07:00:00Z', v: 16866.24}],
      markers: [{t: '2026-12-08T04:00:00Z', kind: 'entry', label: 'Entered'}, {t: '2026-12-11T07:00:00Z', kind: 'peak', label: 'Best +₹16,866'}]}} />)
    const chart = await screen.findByTestId('plotly-chart')
    expect(chart.getAttribute('data-traces')).toBe('P&L|Entry|Peak')
    const markers = screen.getByLabelText('Chart markers')
    expect(within(markers).getByText(/8 Dec, 9:30 AM · Entered/)).toBeInTheDocument()
    expect(within(markers).getByText(/11 Dec, 12:30 PM · Best/)).toBeInTheDocument()
  })

  test('chart_series: fewer than two points gives a message, not a broken chart', () => {
    wrap(<Block block={{type: 'chart_series', points: [{t: '2026-12-08T04:00:00Z', v: 1}]}} />)
    expect(screen.getByText(/Not enough points yet/)).toBeInTheDocument()
    expect(screen.queryByTestId('plotly-chart')).toBeNull()
  })

  test('news_impact: IST time, source, topic, plain sentence, reaction numbers, per-trade ₹ and the footnote', () => {
    wrap(<Block block={{type: 'news_impact', items: [{item_id: 812, published_at: '2026-12-11T07:55:00+00:00', source: 'rbi', title: 'Government Stock - Auction Results: Cut-off', kind: 'ANNOUNCEMENT',
      relevance: 'INDIA_MARKET', topic: 'RATES', relevance_source: 'RULE',
      reaction: {window_minutes: 30, underlying: 'NIFTY50', change_pct: -0.41, expected_abs_pct: 0.12, abnormal_pct: -0.29, baseline_n: 20, label: 'BIG', paper_delayed: false},
      trades: [{episode_id: 9, strategy: 'TEST', pnl_change: -1200, currency: 'INR'}],
      plain: 'NIFTY fell 0.41% in the 30 minutes after this; TEST lost ₹1,200.00 in that window.'}]}} />)
    expect(screen.getByText('11 Dec, 1:25 PM')).toBeInTheDocument()
    expect(screen.getByText('RBI')).toBeInTheDocument()
    expect(screen.getByText('Rates')).toBeInTheDocument()
    expect(screen.getByText(/NIFTY fell 0.41% in the 30 minutes after this/)).toBeInTheDocument()
    expect(screen.getByText('-0.41%')).toBeInTheDocument()
    expect(screen.getByText('-0.29%')).toBeInTheDocument()
    expect(screen.getByText(/= 20 comparison windows/)).toBeInTheDocument()
    expect(within(screen.getByLabelText('Trades during this window')).getByText('-₹1,200.00')).toBeInTheDocument()
    expect(screen.getByText('Shows timing, not proof of cause.')).toBeInTheDocument()
  })

  test('news_impact: missing reaction and empty lists fall back', () => {
    const {unmount} = wrap(<Block block={{type: 'news_impact', items: [{title: 'Headline only', reaction: {label: 'UNAVAILABLE'}}]}} />)
    expect(screen.getByText('Headline only')).toBeInTheDocument()
    expect(screen.getByText('Market reaction not available.')).toBeInTheDocument()
    unmount()
    wrap(<Block block={{type: 'news_impact'}} />)
    expect(screen.getByText('No relevant news in this window.')).toBeInTheDocument()
  })

  test('gate_checks: pass / fail, value vs threshold, margin, enforced vs advisory and the plain meaning', () => {
    wrap(<Block block={{type: 'gate_checks', items: [
      {key: 'rps', name: 'Entry score (RPS)', plain: 'Is option premium rich and is price likely to stay in range?', value: 46.53, threshold: 35, margin: 11.53, passed: true, enforced: true},
      {key: 'tqs', name: 'Trade quality (TQS)', plain: 'A checklist score for the setup.', value: 20.98, threshold: 28, margin: -7.02, passed: false, enforced: false},
    ]}} />)
    const rows = screen.getAllByRole('listitem')
    expect(within(rows[0]).getByText('Pass')).toBeInTheDocument()
    expect(within(rows[0]).getByText(/46\.53 vs 35/)).toBeInTheDocument()
    expect(within(rows[0]).getByText('+11.53')).toBeInTheDocument()
    expect(within(rows[0]).getByText('enforced')).toBeInTheDocument()
    expect(within(rows[0]).getByText('Entry score (RPS)')).toHaveAttribute('data-term', 'RPS')
    expect(within(rows[1]).getByText('Fail')).toBeInTheDocument()
    expect(within(rows[1]).getByText('-7.02')).toHaveClass('negative-text')
    expect(within(rows[1]).getByText('advisory only')).toBeInTheDocument()
    expect(within(rows[1]).getByText('A checklist score for the setup.')).toBeInTheDocument()
  })

  test('gate_checks: missing items falls back', () => {
    wrap(<Block block={{type: 'gate_checks'}} />)
    expect(screen.getByText('No entry checks recorded.')).toBeInTheDocument()
  })

  test('steps: a numbered list; empty renders nothing; unknown block types are skipped', () => {
    const {container, unmount} = wrap(<Block block={{type: 'steps', items: ['Skip NO TRADE setups.', 'Take profit when giveback passes 25%.']}} />)
    expect(container.querySelector('ol')).not.toBeNull()
    expect(screen.getByText('Skip NO TRADE setups.')).toBeInTheDocument()
    expect(screen.getByText('2', {selector: '.intel-step-number'})).toBeInTheDocument()
    unmount()
    const empty = wrap(<><Block block={{type: 'steps'}} /><Block block={{type: 'from_the_future', x: 1} as unknown as ReportBlock} /></>)
    expect(empty.container.querySelector('ol')).toBeNull()
  })
})

describe('sections', () => {
  const sections: ReportSection[] = [
    {id: 'legs', title: 'Legs & fills', importance: 'technical', blocks: [{type: 'text', text: 'legs body'}]},
    {id: 'summary', title: 'Summary', importance: 'primary', default_open: true, blocks: [{type: 'text', text: 'summary body'}]},
    {id: 'mistakes', title: 'Mistakes', importance: 'secondary', blocks: [{type: 'text', text: 'mistakes body'}]},
    {id: 'metrics', title: 'All metrics', importance: 'technical', default_open: true, blocks: [{type: 'text', text: 'metrics body'}]},
    {id: 'learned', title: 'Learned', importance: 'secondary', default_open: false, blocks: [{type: 'text', text: 'learned body'}]},
  ]

  test('primary is open and not foldable, secondary open, technical folded, default_open wins', () => {
    expect(sectionDisplay(sections[1])).toEqual({collapsible: false, defaultOpen: true})
    expect(sectionDisplay(sections[2])).toEqual({collapsible: true, defaultOpen: true})
    expect(sectionDisplay(sections[0])).toEqual({collapsible: true, defaultOpen: false})
    expect(sectionDisplay(sections[3])).toEqual({collapsible: true, defaultOpen: true})
    expect(sectionDisplay(sections[4])).toEqual({collapsible: true, defaultOpen: false})
    expect(sectionDisplay({id: 'old', title: 'Old', blocks: []})).toEqual({collapsible: true, defaultOpen: true})
    expect(orderSections(sections).map((s) => s.id)).toEqual(['summary', 'mistakes', 'learned', 'legs', 'metrics'])
  })

  test('renders primary first, folds technical sections under a divider, and keeps old reports unchanged', async () => {
    const user = userEvent.setup()
    const {container} = wrap(<ReportSections sections={sections} idPrefix="t-sections" />)
    const ids = [...container.querySelectorAll('[data-panel-id]')].map((node) => node.getAttribute('data-panel-id'))
    expect(ids).toEqual(['t-sections-summary', 't-sections-mistakes', 't-sections-learned', 't-sections-legs', 't-sections-metrics'])
    expect(screen.getByText('Technical details')).toBeInTheDocument()
    expect(screen.getByText('summary body').closest('.panel-content')).not.toHaveAttribute('hidden')
    expect(screen.queryByRole('button', {name: 'Summary'})).toBeNull()  // primary cannot be folded away
    expect(screen.getByText('mistakes body').closest('.panel-content')).not.toHaveAttribute('hidden')
    expect(screen.getByText('learned body').closest('.panel-content')).toHaveAttribute('hidden')
    expect(screen.getByText('legs body').closest('.panel-content')).toHaveAttribute('hidden')
    expect(screen.getByText('metrics body').closest('.panel-content')).not.toHaveAttribute('hidden')
    await user.click(screen.getByRole('button', {name: 'Legs & fills'}))
    expect(screen.getByText('legs body').closest('.panel-content')).not.toHaveAttribute('hidden')
  })

  test('a report without importance renders in the original order with every section open', () => {
    const {container} = wrap(<ReportSections idPrefix="t-old" sections={[{id: 'b', title: 'B', blocks: [{type: 'text', text: 'b body'}]}, {id: 'a', title: 'A', blocks: [{type: 'text', text: 'a body'}]}]} />)
    expect([...container.querySelectorAll('[data-panel-id]')].map((node) => node.getAttribute('data-panel-id'))).toEqual(['t-old-b', 't-old-a'])
    expect(screen.getByText('a body').closest('.panel-content')).not.toHaveAttribute('hidden')
    expect(screen.queryByText('Technical details')).toBeNull()
  })
})

describe('learning', () => {
  const base: IntelligenceLesson = {
    id: 4, strategy_key: 'TEST', statement: 'rbi_day loses', status: 'SUPPORTED', predicate: {all: [{metric: 'ctx.news_topic_in_hold', op: 'contains', value: 'RBI'}]},
    expected_effect: {outcome_metric: 'outcome.net_return_bps', direction: 'negative'}, supporting_trades: 10, contradicting_trades: 4, n: 14, forward_trades: 2,
    posterior_mean: 0.86, q_value: 0.04, effect_size_bps: -42, effect_ci_low: -80, effect_ci_high: -5, last_matched_at: null, created_at: '2026-12-01T10:00:00Z',
  }
  const plain: IntelligenceLesson = {...base, plain_title: 'This strategy loses more often on RBI announcement days.',
    plain_summary: 'In 14 matching trades, 10 lost (71%). Likely range 45–88%.', confidence_label: 'Looks real',
    proof: {n: 14, hits: 10, rate: 0.714, interval: [0.45, 0.88], effect_bps: -42, effect_interval_bps: [-80, -5], q_value: 0.04, posterior: 0.86, method: 'Beta posterior, permutation test, Benjamini-Hochberg'}}

  test('the proof line shows n, hits and rate, the range, the effect with its range and q, with tooltips', () => {
    render(<ProofLine lesson={plain} />)
    const proof = screen.getByLabelText('Proof')
    expect(proof).toHaveTextContent('n = 14 trades · 10 matched (71%) · range 45%–88% · effect -42 bps (-80 to -5) · q = 0.040')
    expect(within(proof).getByText('q')).toHaveAttribute('data-term', 'q-value')
    expect(within(proof).getByText('n')).toHaveAttribute('data-term', 'n')
  })

  test('the proof line falls back to the lesson\'s own fields when proof is missing', () => {
    render(<ProofLine lesson={{...base, q_value: null}} />)
    expect(screen.getByLabelText('Proof')).toHaveTextContent('n = 14 trades · effect -42 bps (-80 to -5) · q = not testable yet')
  })

  test('lessons with plain fields render as cards with a confidence chip and folded technical details', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const path = new URL(input, 'http://localhost').pathname
      const ok = (data: unknown) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}))
      if (path.endsWith('/lessons')) return ok([plain, {...base, id: 5, status: 'HYPOTHESIS', plain_title: 'Second lesson'}])
      return ok([])
    }))
    const user = userEvent.setup()
    wrap(<LearningPage />)
    await user.click(await screen.findByRole('tab', {name: 'Lessons'}))
    const card = (await screen.findByText('This strategy loses more often on RBI announcement days.')).closest('article')!
    expect(within(card).getByText('Looks real')).toBeInTheDocument()
    expect(within(card).getByText(/In 14 matching trades, 10 lost/)).toBeInTheDocument()
    expect(within(card).getByText('Technical details')).toBeInTheDocument()
    expect(within(card).getByText('Beta posterior, permutation test, Benjamini-Hochberg')).toBeInTheDocument()
    expect(within(screen.getByText('Second lesson').closest('article')!).getByText('Early hint')).toBeInTheDocument()  // label from status when absent
    expect(screen.getByText(/Patterns being tested over many trades/)).toBeInTheDocument()
  })
})

describe('live alerts', () => {
  const alert = {id: 1, episode_id: 9, rule_id: 'X', severity: 'LOW' as const, text: 't', occurrences: 1, first_seen: '', last_seen: ''}
  test('uses the backend life cycle when present and treats alerts as active otherwise', () => {
    expect(isAlertActive(alert)).toBe(true)
    expect(isAlertActive({...alert, active: false})).toBe(false)
    expect(isAlertActive({...alert, status: 'CLEARED'})).toBe(false)
    expect(isAlertActive({...alert, cleared_at: '2026-12-11T07:00:00Z'})).toBe(false)
    expect(isAlertActive({...alert, cleared_at: null})).toBe(true)
  })
})

describe('pages', () => {
  test('the trades table shows a verdict chip and headline, and the drawer opens with the story', async () => {
    const row = {id: 1, strategy_key: 'TEST', instance_id: 5, instance_name: 'TEST RPS', strategy_version: 1, instrument: 'NIFTY50', asset_family: 'OPTION', execution_mode: 'PAPER',
      currency: 'INR', direction: 'NET_CREDIT', status: 'CLOSED', opened_at: '2026-12-08T04:00:00Z', closed_at: '2026-12-11T09:00:00Z', gross_pnl: '300', commissions: '75', net_pnl: '225',
      pnl_basis: 'FILLS', return_on_risk: null, hold_seconds: 3600, exit_reason: 'SIGNAL', exit_subtype: '', data_quality_flags: [], fill_count: 4,
      verdict: 'LUCKY_WIN', verdict_label: 'Lucky win', headline: 'Made money from time decay despite a weak entry.'}
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const path = new URL(input, 'http://localhost').pathname
      const ok = (data: unknown) => new Response(JSON.stringify({ok: true, data, error: null, meta: {}}))
      if (/review\/?$/.test(path)) return ok({id: 3, episode_id: 1, verdict: 'v', process_grade: 'C', outcome_class: 'WIN', summary: 's', confidence: null, is_fallback: false, prompt_version: 'v4', model: 'm', sample_n: 1,
        strengths: [], open_questions: [], rejected_items: [], mistakes: [], suggestions: [], needs_rereview: false,
        explain: {headline: 'Made money from time decay despite a weak entry.', verdict: 'LUCKY_WIN', source: 'AI', why: [{text: 'Time decay helped a lot', direction: 'helped', reason_code: 'TIME_DECAY'}], next_time: ['Skip NO TRADE setups'], analyst_note: ''}})
      if (/episodes\/1\/?$/.test(path)) return ok({...row, metrics: {}, metrics_version: '5', evidence_hash: 'abc', legs: []})
      return ok([row])
    }))
    const {EpisodesPage} = await import('./EpisodesPage')
    const user = userEvent.setup()
    wrap(<EpisodesPage />)
    const cell = (await screen.findByText('Lucky win')).closest('.intel-verdict-cell')!
    expect(within(cell as HTMLElement).getByText('Made money from time decay despite a weak entry.')).toBeInTheDocument()
    await user.click(screen.getByText('TEST RPS'))
    const dialog = await screen.findByRole('dialog')
    const story = await within(dialog).findByLabelText('Trade story')
    expect(within(story).getByText('+₹225.00')).toBeInTheDocument()
    expect(await within(story).findByText('Time decay helped a lot')).toBeInTheDocument()
    expect(within(story).getByText('AI-written · checked')).toBeInTheDocument()
    expect(await within(dialog).findByText('Skip NO TRADE setups')).toBeInTheDocument()  // next time comes from the review below, not repeated
    expect(within(dialog).getAllByText('Made money from time decay despite a weak entry.')).toHaveLength(1)
    expect(within(dialog).getByText('Numbers and identifiers').closest('section')!.querySelector('.panel-content')).toHaveAttribute('hidden')
  })

  test('the Today page asks for today\'s IST date and links the week view to Learning', async () => {
    const captured: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const url = new URL(input, 'http://localhost')
      captured.push(`${url.pathname}${url.search}`)
      return new Response(JSON.stringify({ok: true, error: null, meta: {}, data: url.pathname.endsWith('/daily') ? {scope: 'daily', date: todayIst(), title: 'Today', report_version: 'D2', content_hash: 'x', frozen: false, artifact_id: null,
        sections: [{id: 'xnse-raw', title: 'Raw table', importance: 'technical', blocks: [{type: 'text', text: 'raw'}]}, {id: 'day_summary', title: 'Day summary', importance: 'primary', blocks: [{type: 'text', text: 'Today: 2 trades closed.'}]}]} : []}))
    }))
    const {SessionsPage} = await import('./SessionsPage')
    const {container} = wrap(<SessionsPage />)
    expect(await screen.findByText('Today: 2 trades closed.')).toBeInTheDocument()
    expect(captured.some((c) => c.includes(`date=${todayIst()}`))).toBe(true)
    expect(screen.getByRole('link', {name: 'Week'})).toHaveAttribute('href', '/intelligence/learning?view=Weekly')
    expect([...container.querySelectorAll('[data-panel-id]')].map((n) => n.getAttribute('data-panel-id'))).toEqual(['intelligence-session-day_summary', 'intelligence-session-xnse-raw'])
  })
})
