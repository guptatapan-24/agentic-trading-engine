import {QueryClient, QueryClientProvider} from '@tanstack/react-query'
import {render, screen, waitFor, within} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'
import type {StrategyInstance} from '../src/api/types'
import {BrokerConsolePage} from '../src/features/broker-console/BrokerConsolePage'
import {MoneyNeededPanel} from '../src/features/strategies/MoneyNeeded'
import {usePreferencesStore} from '../src/stores/preferences'

// Shapes and figures served by the real backend and FinFlock Broker (paper, Kite simulator) on 28 Dec 2026: a one-lot
// NIFTY iron condor held by strategy 1, a flat five-lot one (strategy 2), and strategy 3 with no structure yet.
const sessionId = 'b0391b26-c862-4cd6-96f6-1c259222dfbe'
const session = {id: sessionId, display_name: 'Zerodha paper', broker: 'ZERODHA', mode: 'paper', status: 'CONNECTED', connected: true, deleted_at: null, needs_zerodha_login: false, zerodha_token_expires_at: null}
const breakdown = {source: 'kite', span: '19472.21', exposure: '65867.62', additional: '0.00', mis: '0.00', total: '85339.83', at: '2026-12-28T09:48:50.098513+00:00'}
const account = {
  account_id: 'FFP-SIM001', mode: 'paper', currency: 'INR', initial_capital: '300000.00', cash: '309082.77', available_funds: '223710.44',
  margin_used: '85339.83', realised_pnl: '0.00', unrealised_pnl: '-204.75', charges_today: '130.98', charges_total: '130.98',
  net_liquidation: '299664.27', margin_source: 'kite', margin_breakdown: breakdown as Record<string, unknown>, positions: [], recent_fills: [], ledger: [],
}
const held = {
  instance_id: 1, name: 'Condor held', state: 'LONG', holding: true, legs: [], source: 'kite', problems: [] as string[], note: '',
  next_entry: {selection_id: 1, selected_strategy: 'IRON_CONDOR', legs: [], expired: false},
  margin_now: '85339.83', margin_expiry_day: '151207.45', stress_peak: '85339.83', entry_cash_next_entry: '93195.08',
  recommended: '156240.74', extra_needed: '70900.91', held_answer: null, entry_answer: null,
}
const accountBrief = {cash: '309082.77', available_funds: '223710.44', margin_used: '85339.83', margin_source: 'kite', margin_breakdown: breakdown}
const capital = (strategy: Record<string, unknown> = {}, extra: Record<string, unknown> = {}) => ({
  strategy: {...held, ...strategy}, account: accountBrief, headroom: '152809.53', short: false, as_of: '2026-12-28T09:48:51.873474+00:00', ...extra,
})
const strategy = {id: 1, gateway_session_id: sessionId, currency: 'INR', option_execution: {legs: []}} as unknown as StrategyInstance

const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), {status, headers: {'Content-Type': 'application/json'}})
const ok = (data: unknown) => answer({ok: true, data, error: null, meta: {}})
let requested: string[] = []

function mount(node: React.ReactElement, routes: {account?: unknown; capital?: () => Response; sessions?: unknown[]} = {}) {
  requested = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input).replace(/\/+$/, '')
    requested.push(url)
    if (url.endsWith('/broker-sessions')) return ok(routes.sessions ?? [session])
    if (url.endsWith('/finflock/account')) return ok(routes.account ?? account)
    if (url.endsWith('/capital')) return (routes.capital ?? (() => ok(capital())))()
    return ok([])
  }))
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}})
  return render(<QueryClientProvider client={client}><MemoryRouter>{node}</MemoryRouter></QueryClientProvider>)
}

beforeEach(() => {
  localStorage.clear()
  usePreferencesStore.setState({selectedSessionId: sessionId, selectedAccountId: null, selectedPortfolioId: null})
})
afterEach(() => vi.unstubAllGlobals())

async function marginCard(overrides: Record<string, unknown> = {}) {
  mount(<BrokerConsolePage />, {account: {...account, ...overrides}})
  return (await screen.findByText('Margin used')).closest('article') as HTMLElement
}

describe('Broker console margin', () => {
  test('says the margin is Zerodha exact and shows its parts', async () => {
    const card = await marginCard()
    expect(card).toHaveTextContent('₹85,339.83')
    expect(within(card).getByText('Zerodha exact')).toBeInTheDocument()
    expect(within(card).getByText('SPAN').parentElement).toHaveTextContent('₹19,472.21')
    expect(within(card).getByText('Exposure').parentElement).toHaveTextContent('₹65,867.62')
    expect(within(card).getByText('Expiry day').parentElement).toHaveTextContent('₹0.00')
    expect(within(card).queryByText('Open orders')).not.toBeInTheDocument()
    expect(within(card).queryByText('Intraday equity')).not.toBeInTheDocument()
  })

  test('labels a model estimate, and adds the parts outside F&O so the lines sum to the total', async () => {
    const card = await marginCard({margin_source: 'model', margin_used: '95339.83',
      margin_breakdown: {...breakdown, source: 'model', mis: '2500.00', total: '87839.83'}})
    expect(within(card).getByText('Model estimate')).toBeInTheDocument()
    expect(within(card).getByText('Intraday equity').parentElement).toHaveTextContent('₹2,500.00')
    expect(within(card).getByText('Open orders').parentElement).toHaveTextContent('₹7,500.00')
  })

  test('the 15 % rule is a rough estimate with no made-up parts', async () => {
    const card = await marginCard({margin_source: 'fallback', margin_breakdown: {...breakdown, source: 'fallback', span: null, exposure: null, additional: null}})
    expect(within(card).getByText('Rough estimate')).toBeInTheDocument()
    expect(within(card).queryByText('SPAN')).not.toBeInTheDocument()
  })

  test('a broker that does not say where the margin came from reads unknown', async () => {
    const card = await marginCard({margin_source: undefined, margin_breakdown: undefined})
    expect(within(card).getByText('Unknown')).toBeInTheDocument()
    expect(within(card).queryByText('SPAN')).not.toBeInTheDocument()
  })

  test('no margin in use needs no source', async () => {
    const card = await marginCard({margin_source: 'none', margin_used: '0.00', margin_breakdown: {}})
    expect(card).toHaveTextContent('₹0.00')
    expect(card.querySelector('.status-badge')).toBeNull()
  })
})

describe('Money needed card', () => {
  const metric = (label: string) => screen.getByText(label).closest('article') as HTMLElement

  test('shows margin now, on expiry day, recommended money and the headroom', async () => {
    mount(<MoneyNeededPanel strategy={strategy} />)
    expect(await screen.findByText('Money needed')).toBeInTheDocument()
    await waitFor(() => expect(metric('Margin now')).toHaveTextContent('₹85,339.83'))
    expect(metric('Margin on expiry day')).toHaveTextContent('₹1,51,207.45')
    expect(metric('Recommended money')).toHaveTextContent('₹1,56,240.74')
    expect(metric('Headroom in the account')).toHaveTextContent('₹1,52,809.53')
    expect(metric('Headroom in the account').querySelector('.metric-negative')).toBeNull()
    expect(screen.getByText('Zerodha exact')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  test('a negative headroom is red and says how much is missing', async () => {
    mount(<MoneyNeededPanel strategy={{...strategy, id: 2}} />, {capital: () => ok(capital(
      {instance_id: 2, holding: false, margin_now: '0.00', margin_expiry_day: null, stress_peak: null, entry_cash_next_entry: '465975.39', recommended: '780373.00', extra_needed: '780373.00'},
      {headroom: '-556662.56', short: true}))})
    expect(await screen.findByRole('alert')).toHaveTextContent('₹5,56,662.56')
    expect(metric('Headroom in the account').querySelector('.metric-negative')).toHaveTextContent('-₹5,56,662.56')
    expect(metric('Margin now')).toHaveTextContent('No position open')
    expect(metric('Margin on expiry day')).toHaveTextContent('—')
    expect(metric('Recommended money')).toHaveTextContent('₹4,65,975.39')
  })

  test('an unknown margin shows no figure and no headroom', async () => {
    mount(<MoneyNeededPanel strategy={strategy} />, {capital: () => ok(capital(
      {source: 'unknown', margin_now: null, margin_expiry_day: null, stress_peak: null, entry_cash_next_entry: null, recommended: null, extra_needed: null, problems: ['NIFTY2710525850CE has no broker contract']}, {headroom: null}))})
    expect(await screen.findByText('Unknown')).toBeInTheDocument()
    for (const label of ['Margin now', 'Recommended money', 'Headroom in the account']) expect(metric(label)).toHaveTextContent('—')
    expect(screen.getByText('NIFTY2710525850CE has no broker contract')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  test('with no position and no structure it says so instead of showing money', async () => {
    mount(<MoneyNeededPanel strategy={{...strategy, id: 3}} />, {capital: () => ok(capital(
      {source: 'none', holding: false, note: 'No position and no selected structure yet', next_entry: null, margin_now: null, margin_expiry_day: null, stress_peak: null, entry_cash_next_entry: null, recommended: null, extra_needed: '0.00'}, {headroom: '223710.44'}))})
    expect(await screen.findByText('No position and no selected structure yet')).toBeInTheDocument()
    expect(screen.queryByText('Recommended money')).not.toBeInTheDocument()
  })

  test('says when the broker could not be asked', async () => {
    mount(<MoneyNeededPanel strategy={strategy} />, {capital: () => answer({ok: false, data: null, error: {code: 'BROKER_UNAVAILABLE', message: 'Trading commands require a connected and valid broker gateway session', details: {}}, meta: {}}, 503)})
    expect(await screen.findByText('Money needed is unavailable')).toBeInTheDocument()
    expect(screen.getByText(/connected and valid broker gateway session/)).toBeInTheDocument()
  })

  test('is not shown or asked for outside option strategies on a Zerodha paper session', async () => {
    const cases: [StrategyInstance, unknown[]][] = [
      [{...strategy, option_execution: undefined}, [session]],
      [strategy, [{...session, broker: 'IBKR'}]],
      [strategy, [{...session, mode: 'live'}]],
    ]
    for (const [item, sessions] of cases) {
      const view = mount(<MoneyNeededPanel strategy={item} />, {sessions})
      await waitFor(() => expect(requested.some((url) => url.endsWith('/broker-sessions'))).toBe(true))
      await new Promise((resolve) => setTimeout(resolve, 20))
      expect(screen.queryByText('Money needed')).not.toBeInTheDocument()
      expect(requested.some((url) => url.endsWith('/capital'))).toBe(false)
      view.unmount()
    }
  })
})
