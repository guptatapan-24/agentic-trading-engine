import {render, screen, waitFor, within} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {afterEach, beforeEach, describe, expect, test, vi} from 'vitest'

import App from '../src/App'
import {queryClient} from '../src/app/queryClient'
import type {BrokerGatewaySession, ManualOrderIntentStatus} from '../src/api/types'
import {
  buildZerodhaSessionPayload,
  groupIndianDigits,
  parseCapitalAdjustment,
  parseRupees,
  showZerodhaLogin,
  validateZerodhaSessionDraft,
  zerodhaTokenExpiryLabel,
} from '../src/brokers'
import {formatDateTime, formatInr, formatMoney} from '../src/components/ui/format'
import {ManualOrderTicket} from '../src/features/orders/ManualOrderTicket'
import {
  initialManualOrderDraft,
  orderTypeLabel,
  timeInForceOptions,
  validateManualOrderDraft,
} from '../src/features/orders/manualOrder'
import {browserNavigation} from '../src/features/broker-sessions/useZerodhaLogin'
import {usePreferencesStore} from '../src/stores/preferences'

const now = '2026-12-01T04:00:00Z'
const base = {
  username_hint: '', connected: true, commands_enabled: true, container_status: 'RUNNING', account_count: 1, last_error: '',
  last_gateway_state: {reconciled: true, connected: true, mode: 'paper'}, created_at: now, updated_at: now, provisioned_at: now,
  connected_at: now, last_checked_at: now, deleted_at: null, needs_novnc: false, novnc_url: null, market_data_type: 'LIVE' as const,
}
const zerodhaPaper: BrokerGatewaySession = {
  ...base, id: '44444444-4444-4444-4444-444444444444', display_name: 'Zerodha paper', mode: 'paper', status: 'WAITING_FOR_LOGIN',
  connected: false, broker: 'ZERODHA', initial_capital: '1000000.00', zerodha_user_id: null, zerodha_token_expires_at: null, needs_zerodha_login: true,
}
// The page compares this with the real clock, so a fixed date would expire.
const tokenExpiry = new Date(Date.now() + 12 * 60 * 60 * 1000).toISOString()
const zerodhaLive: BrokerGatewaySession = {
  ...base, id: '55555555-5555-5555-5555-555555555555', display_name: 'Zerodha live', mode: 'live', status: 'CONNECTED',
  broker: 'ZERODHA', initial_capital: null, zerodha_user_id: 'AB1234', zerodha_token_expires_at: tokenExpiry, needs_zerodha_login: false,
}
const ibkrPaper: BrokerGatewaySession = {...base, id: '66666666-6666-6666-6666-666666666666', display_name: 'IBKR paper', mode: 'paper', status: 'WAITING_FOR_LOGIN', broker: 'IBKR'}

// Field names as served by the FinFlock Broker: account_view() in gateway/finflock_broker/broker/finflock/paper.py.
const finflockAccount = {
  account_id: 'FFP-AB1234', mode: 'paper', currency: 'INR', initial_capital: '1000000.00', cash: '987654.32', available_funds: '950000.00',
  margin_used: '37654.32', realised_pnl: '1234.50', unrealised_pnl: '-250.00', charges_today: '61.47', charges_total: '120.94', net_liquidation: '1001234.50',
  positions: [{symbol: 'NIFTY50', local_symbol: 'NIFTY26DEC24000CE', exchange: 'NFO', quantity: '75', average_price: '120.50', last_price: '118.00', unrealised_pnl: '-187.50', realised_pnl: '0', product: 'NRML'}],
  recent_fills: [{execution_id: 'FF-1', symbol: 'NIFTY50', local_symbol: 'NIFTY26DEC24000CE', side: 'BOT', quantity: '75', price: '120.50', executed_at: now, commission: '61.47',
    charges: {brokerage: '20.00', stt: '0.00', exchange: '31.80', sebi: '0.01', stamp: '0.27', gst: '9.39'}}],
  ledger: [{created_at: now, kind: 'CHARGES', amount: '-61.47', balance_after: '987654.32', reference: 'FF-1', description: 'Zerodha charges'}],
}

describe('Zerodha session form validation', () => {
  test('accepts Indian-grouped capital and builds the Zerodha payload', () => {
    const draft = {displayName: '', mode: 'paper' as const, initialCapital: '10,00,000'}
    expect(validateZerodhaSessionDraft(draft)).toEqual({})
    expect(buildZerodhaSessionPayload(draft)).toEqual({display_name: 'Paper Zerodha', broker: 'ZERODHA', mode: 'paper', initial_capital: '1000000.00'})
    expect(parseRupees('₹ 25,00,000.50')).toBe(2500000.5)
    expect(groupIndianDigits(12345678)).toBe('1,23,45,678')
  })

  test('rejects missing, zero, malformed and oversized capital for paper only', () => {
    for (const initialCapital of ['', '0', 'abc', '-5', '1.234', '99,99,99,99,99,999']) {
      expect(validateZerodhaSessionDraft({displayName: 'x', mode: 'paper', initialCapital}).initialCapital).toBeTruthy()
    }
    expect(validateZerodhaSessionDraft({displayName: 'x', mode: 'live', initialCapital: ''})).toEqual({})
    expect(buildZerodhaSessionPayload({displayName: ' Main ', mode: 'live', initialCapital: '10,00,000'})).toEqual({display_name: 'Main', broker: 'ZERODHA', mode: 'live', initial_capital: null})
    expect(validateZerodhaSessionDraft({displayName: 'x'.repeat(129), mode: 'paper', initialCapital: '1'}).displayName).toBeTruthy()
  })

  test('parses signed capital adjustments', () => {
    expect(parseCapitalAdjustment('1,00,000')).toBe(100000)
    expect(parseCapitalAdjustment('-50,000')).toBe(-50000)
    expect(parseCapitalAdjustment('0')).toBeNull()
    expect(parseCapitalAdjustment('x')).toBeNull()
  })
})

describe('Zerodha login button visibility', () => {
  test('shows only for Zerodha sessions that need a login', () => {
    expect(showZerodhaLogin(zerodhaPaper)).toBe(true)
    expect(showZerodhaLogin({...zerodhaPaper, needs_zerodha_login: false})).toBe(true)
    expect(showZerodhaLogin({...zerodhaPaper, status: 'CONNECTED', needs_zerodha_login: true})).toBe(true)
    expect(showZerodhaLogin(zerodhaLive)).toBe(false)
    expect(showZerodhaLogin(ibkrPaper)).toBe(false)
    expect(showZerodhaLogin({...ibkrPaper, broker: undefined})).toBe(false)
    expect(showZerodhaLogin({...zerodhaPaper, deleted_at: now})).toBe(false)
    expect(showZerodhaLogin(null)).toBe(false)
  })

  test('offers the login on a Zerodha session that is not connected, even with a valid token (after a redeploy)', () => {
    const validToken = {...zerodhaPaper, needs_zerodha_login: false, zerodha_token_expires_at: '2026-12-06T00:30:00Z'}
    for (const status of ['DISCONNECTED', 'ERROR', 'STARTING', 'CREATING', 'LOGIN_FAILED'] as const) {
      expect(showZerodhaLogin({...validToken, status})).toBe(true)
    }
    for (const status of ['CONNECTED', 'STOPPING', 'DELETED'] as const) {
      expect(showZerodhaLogin({...validToken, status})).toBe(false)
    }
  })

  test('labels the Kite token expiry in IST', () => {
    expect(zerodhaTokenExpiryLabel('2026-12-02T00:30:00Z', new Date(now))).toBe('valid until 06:00 IST (2 Dec)')
    expect(zerodhaTokenExpiryLabel('2026-12-01T00:30:00Z', new Date(now))).toBe('expired at 06:00 IST (1 Dec)')
    expect(zerodhaTokenExpiryLabel(null)).toBe('No token')
  })
})

describe('console money formatting', () => {
  test('renders INR with the rupee sign and Indian grouping', () => {
    expect(formatInr('1000000.00')).toBe('₹10,00,000.00')
    expect(formatMoney('12345678.9', 'INR')).toBe('₹1,23,45,678.90')
    expect(formatInr('-250')).toContain('₹250.00')
    expect(formatInr('-250').startsWith('-')).toBe(true)
    expect(formatInr(null)).toBe('—')
  })
})

describe('Zerodha order-type labels', () => {
  test('maps engine order types to Kite names and drops GTC', () => {
    expect(['MKT', 'LMT', 'STP', 'STP_LMT'].map((type) => orderTypeLabel(type as never, 'ZERODHA'))).toEqual(['Market', 'Limit', 'SL-M', 'SL'])
    expect(orderTypeLabel('STP', 'IBKR')).toBe('STP')
    expect(timeInForceOptions('ZERODHA')).toEqual(['DAY'])
    expect(timeInForceOptions('IBKR')).toEqual(['DAY', 'GTC'])
    const draft = {...initialManualOrderDraft, timeInForce: 'GTC' as const}
    expect(validateManualOrderDraft(draft, [], 'ZERODHA').timeInForce).toBe('Zerodha orders support DAY only.')
    expect(validateManualOrderDraft(draft, [], 'IBKR').timeInForce).toBeUndefined()
  })

  test('the ticket shows Kite names, no GTC, and no IBKR 201 override for a Zerodha session', () => {
    const confirmation: ManualOrderIntentStatus = {intent_id: 9, confirmation: {required: true, warning_code: '201', warning_message: 'x', can_confirm: true}} as unknown as ManualOrderIntentStatus
    render(<ManualOrderTicket instruments={[]} positions={[]} session={zerodhaLive} account={null} portfolio={null} pending={false} polling={false}
      pollTimedOut={false} error={null} result={confirmation} allowLiveTrading quotePending={false} quoteError={null}
      onInstrumentChange={() => undefined} onSubmit={() => undefined} />)
    expect(within(screen.getByLabelText('Order type')).getAllByRole('option').map((option) => option.textContent)).toEqual(['Market', 'Limit', 'SL-M', 'SL'])
    expect(within(screen.getByLabelText('Time in force')).getAllByRole('option').map((option) => option.textContent)).toEqual(['DAY'])
    expect(screen.queryByRole('dialog', {name: 'IBKR Order Warning'})).not.toBeInTheDocument()
    expect(screen.getByText(/live Zerodha account/)).toBeInTheDocument()
  })
})

describe('Zerodha pages', () => {
  let requests: {path: string; method: string; body: Record<string, unknown>; headers: Headers}[] = []
  let sessions: BrokerGatewaySession[] = []

  beforeEach(() => {
    localStorage.clear(); queryClient.clear(); requests = []
    sessions = [zerodhaPaper, zerodhaLive, ibkrPaper]
    usePreferencesStore.setState({selectedSessionId: null, selectedAccountId: null, selectedPortfolioId: null})
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      const path = (new URL(input, 'http://localhost').pathname.split('/api/v1/')[1] || '').replace(/\/$/, '')
      const method = init?.method || 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : {}
      requests.push({path, method, body, headers: new Headers(init?.headers)})
      let data: unknown = []
      if (path === 'broker-sessions' && method === 'GET') data = sessions
      else if (path === 'broker-sessions' && method === 'POST') data = {...zerodhaPaper, id: '77777777-7777-7777-7777-777777777777', display_name: String(body.display_name)}
      else if (path.endsWith('zerodha/login-url')) data = {login_url: 'https://kite.zerodha.com/connect/login?v=3&api_key=k'}
      else if (path.endsWith('finflock/account')) data = path.includes(zerodhaLive.id) ? {...finflockAccount, mode: 'live', account_id: 'AB1234'} : finflockAccount
      else if (path.endsWith('finflock/capital') || path.endsWith('finflock/reset')) data = {accepted: true}
      else if (path === 'system') data = {mode: 'MULTI_SESSION', allow_live_trading: false, broker_deployment: {available: true, ready: true, missing: [], invalid: []}, global_kill_switch: false, material_breaks: 0, time: now}
      else if (path === 'auth/session') data = {is_authenticated: true, is_admin: true, username: 'tester'}
      return {ok: true, status: 200, json: async () => ({ok: true, data, error: null, meta: {}})} as Response
    }))
  })
  afterEach(() => {vi.unstubAllGlobals(); vi.restoreAllMocks()})

  test('creates a Zerodha paper session and starts the Kite login from its card', async () => {
    const assign = vi.spyOn(browserNavigation, 'assign').mockImplementation(() => undefined)
    window.history.replaceState({}, '', '/broker-sessions')
    const user = userEvent.setup(); render(<App />)
    const zerodhaCard = (await screen.findByRole('heading', {name: 'Zerodha paper'})).closest('article')!
    expect(within(zerodhaCard).queryByText(/noVNC/)).not.toBeInTheDocument()
    expect(within(zerodhaCard).queryByRole('button', {name: /Re-enter credentials/})).not.toBeInTheDocument()
    const liveCard = screen.getByRole('heading', {name: 'Zerodha live'}).closest('article')!
    expect(within(liveCard).queryByRole('button', {name: /Login with Zerodha/})).not.toBeInTheDocument()
    expect(within(liveCard).getByText(/valid until \d\d:\d\d IST/)).toBeInTheDocument()
    expect(within(liveCard).getAllByText(/AB1234/).length).toBeGreaterThan(0)

    expect(screen.getByLabelText('Broker')).toHaveValue('ZERODHA')
    expect(screen.queryByLabelText('IBKR username')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Starting virtual capital')).toHaveValue('10,00,000')
    await user.click(screen.getByLabelText('Live'))
    expect(screen.getByRole('alert')).toHaveTextContent('ALLOW_LIVE_TRADING')
    expect(screen.queryByLabelText('Starting virtual capital')).not.toBeInTheDocument()
    await user.click(screen.getByLabelText('Paper'))
    const capital = screen.getByLabelText('Starting virtual capital')
    await user.clear(capital); await user.type(capital, '0')
    expect(screen.getByText(/more than ₹0/)).toBeInTheDocument()
    expect(screen.getByRole('button', {name: 'Start session'})).toBeDisabled()
    await user.clear(capital); await user.type(capital, '2500000'); await user.tab()
    expect(capital).toHaveValue('25,00,000')
    await user.click(screen.getByRole('button', {name: 'Start session'}))
    await waitFor(() => expect(requests.find((item) => item.path === 'broker-sessions' && item.method === 'POST')?.body).toEqual({display_name: 'Paper Zerodha', broker: 'ZERODHA', mode: 'paper', initial_capital: '2500000.00'}))

    await user.click(within(zerodhaCard).getByRole('button', {name: /Login with Zerodha/}))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://kite.zerodha.com/connect/login?v=3&api_key=k'))
    expect(requests.some((item) => item.path === `broker-sessions/${zerodhaPaper.id}/zerodha/login-url` && item.method === 'GET')).toBe(true)
  })

  test('shows the Zerodha callback result and clears it from the URL', async () => {
    window.history.replaceState({}, '', `/ibkr-sessions?zerodha_login=ok&session=${zerodhaLive.id}`)
    render(<App />)
    expect(await screen.findByText(/Zerodha login complete/)).toBeInTheDocument()
    await waitFor(() => expect(window.location.search).toBe(''))
    expect(window.location.pathname).toBe('/broker-sessions')
    await waitFor(() => expect(usePreferencesStore.getState().selectedSessionId).toBe(zerodhaLive.id))
  })

  test('broker console shows INR balances, charges, and paper-only actions with idempotency keys', async () => {
    usePreferencesStore.setState({selectedSessionId: zerodhaPaper.id})
    window.history.replaceState({}, '', '/broker-console')
    const user = userEvent.setup(); render(<App />)
    expect(await screen.findByText('Broker not connected — log in with Zerodha')).toBeInTheDocument()
    const metrics = await screen.findByLabelText('FinFlock account metrics')
    expect(within(metrics).getByText('₹10,01,234.50')).toBeInTheDocument()
    expect(within(metrics).getByText('₹9,87,654.32')).toBeInTheDocument()
    expect(within(metrics).getByText('₹61.47')).toBeInTheDocument()
    expect(screen.getAllByText('NIFTY26DEC24000CE', {selector: 'strong'})).toHaveLength(2)
    await user.click(screen.getByLabelText('Charges FF-1'))
    expect(screen.getByText('Exchange txn')).toBeInTheDocument()
    expect(screen.getByText('₹31.80')).toBeInTheDocument()

    await user.click(screen.getByRole('button', {name: /Add \/ withdraw virtual capital/}))
    await user.click(screen.getByLabelText('Withdraw'))
    await user.type(screen.getByLabelText('Capital amount'), '50000')
    await user.click(screen.getByRole('button', {name: 'Withdraw ₹50,000.00'}))
    await waitFor(() => expect(requests.find((item) => item.path.endsWith('finflock/capital'))?.body).toEqual({amount: '-50000.00'}))
    expect(requests.find((item) => item.path.endsWith('finflock/capital'))?.headers.get('Idempotency-Key')).toBeTruthy()

    await user.click(screen.getByRole('button', {name: /Reset account/}))
    const dialog = screen.getByRole('dialog', {name: 'Reset the paper account?'})
    expect(within(dialog).getByLabelText('Reset starting capital')).toHaveValue('10,00,000')
    expect(within(dialog).getByRole('button', {name: 'Reset account'})).toBeDisabled()
    await user.click(within(dialog).getByRole('checkbox'))
    await user.click(within(dialog).getByRole('button', {name: 'Reset account'}))
    await waitFor(() => expect(requests.find((item) => item.path.endsWith('finflock/reset'))?.body).toEqual({initial_capital: '1000000.00'}))
    expect(requests.find((item) => item.path.endsWith('finflock/reset'))?.headers.get('Idempotency-Key')).toBeTruthy()
  })

  test('broker console shows the served position prices, charge lines and ledger entries', async () => {
    usePreferencesStore.setState({selectedSessionId: zerodhaPaper.id})
    window.history.replaceState({}, '', '/broker-console')
    render(<App />)
    await screen.findByLabelText('FinFlock account metrics')
    const panel = (title: string) => within(screen.getByRole('heading', {name: title}).closest('section')!)
    const positions = panel('Positions')
    expect.soft(positions.queryByText('₹120.50')).toBeInTheDocument()
    expect.soft(positions.queryByText('₹118.00')).toBeInTheDocument()
    const fills = panel('Recent fills')
    expect.soft(fills.queryByText('NIFTY26DEC24000CE')).toBeInTheDocument()
    expect.soft(fills.getByText('Exchange txn').parentElement).toHaveTextContent('₹31.80')
    expect.soft(fills.getByText('Stamp duty').parentElement).toHaveTextContent('₹0.27')
    const ledger = panel('Cash ledger')
    expect.soft(ledger.queryByText(formatDateTime(now))).toBeInTheDocument()
    expect.soft(ledger.queryByText('Zerodha charges')).toBeInTheDocument()
    expect.soft(ledger.queryByText('₹9,87,654.32')).toBeInTheDocument()
  })

  test('broker console disables capital actions for a live session', async () => {
    sessions = [zerodhaLive, ibkrPaper]
    usePreferencesStore.setState({selectedSessionId: zerodhaLive.id})
    window.history.replaceState({}, '', '/broker-console')
    render(<App />)
    await screen.findByLabelText('FinFlock account metrics')
    expect(screen.getByText('AB1234', {selector: 'strong'})).toBeInTheDocument()
    expect(screen.getByRole('button', {name: /Add \/ withdraw virtual capital/})).toBeDisabled()
    expect(screen.getByRole('button', {name: /Reset account/})).toBeDisabled()
    expect(screen.queryByText('Broker not connected — log in with Zerodha')).not.toBeInTheDocument()
  })

  test('a reload keeps the chosen Zerodha session although a newer IBKR session sorts first (errorfixx.md F7)', async () => {
    sessions = [ibkrPaper, zerodhaPaper]
    usePreferencesStore.setState({selectedSessionId: zerodhaPaper.id})
    window.history.replaceState({}, '', '/broker-console')
    render(<App />)
    await screen.findByLabelText('FinFlock account metrics')
    expect(usePreferencesStore.getState().selectedSessionId).toBe(zerodhaPaper.id)
  })

  test('with nothing chosen yet, the Zerodha session is preferred over a newer IBKR one', async () => {
    sessions = [ibkrPaper, zerodhaPaper]
    window.history.replaceState({}, '', '/broker-console')
    render(<App />)
    await waitFor(() => expect(usePreferencesStore.getState().selectedSessionId).toBe(zerodhaPaper.id))
  })
})
