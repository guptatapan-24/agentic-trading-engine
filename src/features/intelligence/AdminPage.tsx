import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {Link} from 'react-router-dom'
import {DataTable, EmptyState, ErrorState, PageHeader, Skeleton, StatusBadge, TerminalMetric, TerminalPanel, type DataColumn} from '../../components/ui'
import {ADMIN_MONITOR_KEY, adminQueries, restoreCard, type AdminMonitor, type ArchivedCard, type KnowledgeFinding, type DataHealth, type KnowledgeOverview, type PredictionsOverview, type TradeProblem, type UsageRow} from './admin'
import {IntelligenceTabs} from './IntelligenceTabs'
import {formatIst} from './time'
import './intelligence.css'

const PURPOSES: Record<string, string> = {
  TRADE_REVIEW: 'Trade reviews', WEEKLY_REVIEW: 'Weekly reviews', SESSION: 'Daily summaries', LIVE_COMMENTARY: 'Live explanations',
  CONTEXT_RELEVANCE: 'News sorting', EVAL: 'Quality tests', CHAT: 'Assistant answers', CHAT_PLAN: 'Assistant planning', KNOWLEDGE_KEEPER: 'Knowledge Keeper', MORNING: 'Morning insight',
}
type Usage = AdminMonitor['ai']['usage']
const usd = (value: string) => `$${Number(value).toFixed(2)}`
const count = (value: number) => value.toLocaleString('en-IN')
const plainName = (code: string) => PURPOSES[code] ?? code.replaceAll('_', ' ').toLowerCase().replace(/^./, (c) => c.toUpperCase())

function usageColumns<T extends UsageRow>(header: string, name: (row: T) => string): DataColumn<T>[] {
  return [
    {id: 'name', header, cell: name},
    {id: 'requests', header: 'Requests', align: 'right', className: 'mono', cell: (row) => count(row.requests)},
    {id: 'failures', header: 'Failed', align: 'right', className: 'mono', cell: (row) => count(row.failures)},
    {id: 'cost', header: 'Cost', align: 'right', className: 'mono', cell: (row) => usd(row.cost_usd)},
  ]
}

const problemColumns: DataColumn<TradeProblem>[] = [
  {id: 'meaning', header: 'Problem', cell: (row) => row.meaning},
  {id: 'severity', header: 'Level', cell: (row) => <StatusBadge status={row.severity === 'SERIOUS' ? 'Serious' : 'Notice'} tone={row.severity === 'SERIOUS' ? 'critical' : 'warning'} />},
  {id: 'count', header: 'Trades', align: 'right', className: 'mono', cell: (row) => count(row.count)},
  {id: 'ids', header: 'Trade numbers', cell: (row) => <span className="mono">{row.episode_ids.slice(0, 8).join(', ')}{row.count > 8 ? ' …' : ''}</span>},
]

const SHELVES: [string, string][] = [['SYSTEM', 'System guide'], ['PAGE', 'Pages'], ['STRATEGY', 'Strategies'], ['MARKET', 'Market memory'], ['LESSON', 'Lessons']]
const RUN_STATUS: Record<string, string> = {DONE: 'Finished', PARTIAL: 'Finished with problems', RUNNING: 'Running'}

const findingColumns: DataColumn<KnowledgeFinding & {id: string}>[] = [
  {id: 'text', header: 'What it noticed', cell: (row) => row.text},
  {id: 'by', header: 'Found by', cell: (row) => (row.by_ai ? 'AI' : 'Fixed check')},
  {id: 'keys', header: 'About', cell: (row) => <span className="mono">{row.keys.join(', ') || '—'}</span>},
]

function Knowledge({data}: {data: KnowledgeOverview}) {
  const client = useQueryClient()
  const undo = useMutation({mutationFn: restoreCard, onSuccess: () => client.invalidateQueries({queryKey: ADMIN_MONITOR_KEY})})
  const run = data.last_run
  const failed = run ? Object.entries(run.steps).filter(([, step]) => 'error' in step).map(([name]) => plainName(name)) : []
  const archivedColumns: DataColumn<ArchivedCard>[] = [
    {id: 'title', header: 'Item', cell: (row) => row.title},
    {id: 'reason', header: 'Why', cell: (row) => row.reason},
    {id: 'when', header: 'When', cell: (row) => formatIst(row.archived_at)},
    {id: 'undo', header: 'Undo', cell: (row) => <button type="button" className="button-secondary" disabled={undo.isPending} aria-label={`Bring back ${row.title}`} onClick={() => undo.mutate(row.id)}>Bring back</button>},
  ]
  return <TerminalPanel id="intelligence-admin-knowledge" title="Knowledge base" description="Kept tidy every night by the Knowledge Keeper. It archives, never deletes, and never touches trades.">
    {!data.enabled && <p className="inline-note" role="note">The knowledge base is switched off on this server.</p>}
    <div className="intel-stat-strip">
      {SHELVES.map(([key, label]) => <TerminalMetric key={key} label={label} value={count(data.shelves[key]?.ACTIVE ?? 0)} helper={data.shelves[key]?.ARCHIVED ? `${count(data.shelves[key].ARCHIVED)} archived` : 'items'} />)}
      <TerminalMetric label="Market days" value={count(data.market_days)} helper={data.newest_market_day ? `Newest ${data.newest_market_day}` : 'None yet'} />
      <TerminalMetric label="Last night's run" value={run ? RUN_STATUS[run.status] ?? run.status : 'Not yet'} trend={failed.length ? 'negative' : 'neutral'}
        helper={failed.length ? `Failed: ${failed.join(', ')}` : formatIst(run?.started_at)} />
    </div>
    {Boolean(run?.findings.length) && <DataTable rows={run!.findings.map((finding, index) => ({...finding, id: String(index)}))} columns={findingColumns} getRowKey={(row) => row.id} caption="Noticed by the Knowledge Keeper" emptyTitle="Nothing to report" />}
    {undo.isError && <p className="inline-note" role="alert">Could not bring it back: {undo.error.message}</p>}
    <DataTable rows={data.archived} columns={archivedColumns} getRowKey={(row) => String(row.id)} caption="Archived items" emptyTitle="Nothing is archived" />
  </TerminalPanel>
}

const METHODS = {ML: 'Learning engine', SIMILAR: 'Similar markets', LONG_RUN: 'All past weeks'}
const EXAMS: [keyof PredictionsOverview['learning']['exams'], string][] = [['SIMILARITY', 'Similar markets'], ['WIN_CHANCE', 'Learning engine'], ['VOLATILITY', 'Volatility']]
const recordText = (record: {forecasts: number; right: number}) => (record.forecasts ? `${count(record.right)} of ${count(record.forecasts)}` : 'None yet')

function Predictions({data}: {data: PredictionsOverview}) {
  const {learning, morning, ideas} = data
  const exams = EXAMS.flatMap(([kind, name]) => { const exam = learning.exams[kind]; return exam ? [{kind, name, ...exam}] : [] })
  const examColumns: DataColumn<(typeof exams)[number]>[] = [
    {id: 'name', header: 'Exam', cell: (row) => row.name},
    {id: 'result', header: 'Result', cell: (row) => <StatusBadge status={row.passed ? 'Better' : 'Not better'} tone={row.passed ? 'positive' : 'neutral'} />},
    {id: 'relative', header: 'Improvement over the simple method', align: 'right', className: 'mono', cell: (row) => (row.relative === null ? '—' : `${row.relative > 0 ? '+' : ''}${(row.relative * 100).toFixed(1)}%`)},
    {id: 'weeks', header: 'Unseen weeks', align: 'right', className: 'mono', cell: (row) => count(row.weeks ?? 0)},
    {id: 'to', header: 'Learned up to', cell: (row) => row.trained_to},
  ]
  return <TerminalPanel id="intelligence-admin-predictions" title="Forecasts and learning" description="Learns in the background and switches itself on or off. It never places, sizes or stops a trade.">
    {!data.enabled && <p className="inline-note" role="note">Forecasts are switched off on this server.</p>}
    <div className="intel-stat-strip">
      <TerminalMetric label="Method people see" value={METHODS[learning.method]} helper={`Learning engine ${learning.unlocked ? 'on' : 'locked'}: ${learning.conditions.filter((c) => c.passed).length} of ${learning.conditions.length} checks passed`} />
      <TerminalMetric label="NIFTY ranges right" value={recordText(learning.market_record)} helper="About 8 of 10 is correct" />
      <TerminalMetric label="Strategy ranges right" value={recordText(learning.track_record)} helper="About 8 of 10 is correct" />
      <TerminalMetric label="Replayed trades" value={count(learning.replays.trades)} helper={learning.replays.to ? `${learning.replays.from} to ${learning.replays.to}` : 'Not built yet'} />
      <TerminalMetric label="Ideas opened" value={`${count(ideas.FOLLOWED ?? 0)} of ${count(Object.values(ideas).reduce((sum, n) => sum + n, 0))}`} helper={`${count(ideas.DISMISSED ?? 0)} marked as not for us`} />
      {data.idea_scoreboard && <TerminalMetric label="Ideas that would have worked" value={data.idea_scoreboard.scored ? `${count(data.idea_scoreboard.worked)} of ${count(data.idea_scoreboard.scored)}` : 'None checked yet'} helper={`Checked ${data.idea_scoreboard.after_days} days after the idea, on replays`} />}
      <TerminalMetric label="Morning insight" value={morning.enabled ? morning.day ?? 'Not yet' : 'Off'} helper={morning.built_at ? `${formatIst(morning.built_at)}, ${morning.ai_sentences ? 'worded by AI' : 'prepared text'}` : 'Made at 08:30 on trading days'} />
    </div>
    <DataTable rows={exams} columns={examColumns} getRowKey={(row) => row.kind} caption="Exams on weeks the method had not seen" emptyTitle="No training yet" />
  </TerminalPanel>
}

type Report = NonNullable<PredictionsOverview['assistant']>['reports'][number]
const reportColumns: DataColumn<Report>[] = [
  {id: 'at', header: 'When', cell: (row) => formatIst(row.at)},
  {id: 'question', header: 'Question', cell: (row) => row.question},
  {id: 'answer', header: 'Answer given', cell: (row) => row.answer},
  {id: 'note', header: 'What is wrong', cell: (row) => row.note || '—'},
]

function AssistantHealth({data}: {data: NonNullable<PredictionsOverview['assistant']>}) {
  return <TerminalPanel id="intelligence-admin-assistant" title="Assistant" description="Chats are never saved. Only answers someone marked as wrong are kept, so the cause can be fixed.">
    {!data.enabled && <p className="inline-note" role="note">The Assistant is switched off on this server.</p>}
    <div className="intel-stat-strip"><TerminalMetric label="Taught items in use" value={count(data.taught)} helper="House rules, ideas and facts people confirmed" />
      <TerminalMetric label="Answers marked wrong" value={count(data.reports_open)} helper="Waiting to be looked at" /></div>
    <DataTable rows={data.reports} columns={reportColumns} getRowKey={(row) => String(row.id)} caption="Answers marked as wrong" emptyTitle="No answer was marked as wrong" />
  </TerminalPanel>
}

const SOURCE_STATES: Record<string, string> = {OK: 'Working', DISABLED: 'Off', NOT_CONFIGURED: 'Not set up', FAILING: 'Failing', NO_DATA_YET: 'No data yet'}
const sourceColumns: DataColumn<DataHealth['sources'][number]>[] = [
  {id: 'name', header: 'Source', cell: (row) => row.name},
  {id: 'state', header: 'State', cell: (row) => <StatusBadge status={SOURCE_STATES[row.state] ?? row.state} tone={row.state === 'OK' ? 'positive' : row.state === 'FAILING' ? 'critical' : 'neutral'} />},
  {id: 'when', header: 'Last answer', cell: (row) => formatIst(row.last_success)},
  {id: 'items', header: 'Items', align: 'right', className: 'mono', cell: (row) => count(row.items_total)},
]

function Data({data}: {data: DataHealth}) {
  const missing = data.options.missing_sessions ?? []
  return <TerminalPanel id="intelligence-admin-data" title="Data health" description="Last night's option data, and the news and calendar sources">
    <div className="intel-stat-strip">
      <TerminalMetric label="Newest option data" value={data.options.latest_session ?? 'Unknown'} trend={missing.length ? 'negative' : 'neutral'}
        helper={missing.length ? `Missing: ${missing.slice(-3).join(', ')}` : data.options.message || 'Nothing is missing'} />
    </div>
    <DataTable rows={data.sources} columns={sourceColumns} getRowKey={(row) => row.name} caption="News and calendar sources" emptyTitle="No sources" />
  </TerminalPanel>
}

function Monitor({data}: {data: AdminMonitor}) {
  const {usage} = data.ai
  const {budget} = data.operations
  const limit = Number(budget.daily_usd)
  const trades = data.trade_data
  return <>
    <div className="intel-stat-strip">
      <TerminalMetric label="AI cost today" value={usd(budget.spent_today_usd)} trend={budget.exhausted ? 'negative' : 'neutral'}
        helper={budget.exhausted ? 'Daily limit reached: AI calls are paused' : limit > 0 ? `Daily limit ${usd(budget.daily_usd)}` : 'No daily limit set'} />
      <TerminalMetric label={`AI cost, last ${usage.days} days`} value={usd(usage.cost_usd)} helper={`${count(usage.requests)} requests`} />
      <TerminalMetric label="AI connection" value={data.ai.connection === 'OPEN' ? 'Paused' : 'Ready'} trend={data.ai.connection === 'OPEN' ? 'negative' : 'neutral'}
        helper={data.ai.connection === 'OPEN' ? 'Too many recent failures; retries by itself' : 'No recent run of failures'} />
      <TerminalMetric label="Reviews waiting" value={count(data.operations.reviews_pending)} helper={`Last AI review ${formatIst(data.operations.last_model_review_at)}`} />
      <TerminalMetric label="Clean trade records" value={`${count(trades.clean)} of ${count(trades.checked)}`} trend={trades.with_serious_problem ? 'negative' : 'neutral'}
        helper={trades.with_serious_problem ? `${count(trades.with_serious_problem)} with a serious problem` : 'No serious problems found'} />
    </div>
    {usage.requests_without_cost > 0 && <p className="inline-note" role="note">{count(usage.requests_without_cost)} requests came back without a price, so the real cost is higher than shown here.</p>}
    <TerminalPanel id="intelligence-admin-purpose" title="What the AI was used for" description={`Last ${usage.days} days`}>
      <DataTable rows={usage.by_purpose} columns={usageColumns('Purpose', (row: Usage['by_purpose'][number]) => plainName(row.purpose))} getRowKey={(row) => row.purpose} caption="AI usage by purpose" emptyTitle="No AI calls yet" />
    </TerminalPanel>
    <TerminalPanel id="intelligence-admin-model" title="AI models used">
      <DataTable rows={usage.by_model} columns={usageColumns('Model', (row: Usage['by_model'][number]) => row.model || 'Not recorded')} getRowKey={(row) => `${row.provider}|${row.model}`} caption="AI usage by model" emptyTitle="No AI calls yet" />
    </TerminalPanel>
    <TerminalPanel id="intelligence-admin-day" title="AI usage by day" description="Days are counted in UTC, like the daily limit">
      <DataTable rows={[...usage.by_day].reverse()} columns={usageColumns('Day', (row: Usage['by_day'][number]) => row.day)} getRowKey={(row) => row.day} caption="AI usage by day" emptyTitle="No AI calls yet" />
    </TerminalPanel>
    <TerminalPanel id="intelligence-admin-trades" title="Trade record check" description="Problems are only reported. No trade is changed or deleted.">
      <DataTable rows={trades.problems} columns={problemColumns} getRowKey={(row) => row.code} caption="Trade record problems" emptyTitle={trades.checked ? 'No problems found' : 'No trades stored yet'} />
    </TerminalPanel>
    <Predictions data={data.predictions} />
    {data.predictions.assistant && <AssistantHealth data={data.predictions.assistant} />}
    <Data data={data.data} />
    <Knowledge data={data.knowledge} />
    <p className="inline-note">Updated {formatIst(data.generated_at)}</p>
  </>
}

/** Monitoring for the admin. Nothing here can change a trade, a strategy or a setting; the one action brings back an archived knowledge item. */
export function AdminPage() {
  const status = useQuery(adminQueries.status())
  const signedIn = Boolean(status.data?.signed_in)
  const monitor = useQuery(adminQueries.monitor(signedIn))
  return <>
    <PageHeader eyebrow="Intelligence / Monitoring" title="Monitoring" description="AI usage and cost, system state, and the quality of stored trades. Nothing here can change a trade or a strategy." />
    <IntelligenceTabs />
    {status.isLoading && <Skeleton lines={6} height={280} />}
    {status.isError && <ErrorState title="Could not check the admin sign-in" error={status.error} onRetry={() => void status.refetch()} />}
    {status.data && !signedIn && <EmptyState title="Admin sign-in needed"
      description={status.data.available ? 'Use "Sign in as admin" at the top of this page.' : 'Admin sign-in is not set up on this server.'}
      action={<Link to="/intelligence/sessions">Back to Today</Link>} />}
    {signedIn && monitor.isLoading && <Skeleton lines={8} height={360} />}
    {signedIn && monitor.isError && <ErrorState title="Could not load monitoring" error={monitor.error} onRetry={() => { void status.refetch(); void monitor.refetch() }} />}
    {signedIn && monitor.data && <Monitor data={monitor.data} />}
  </>
}
