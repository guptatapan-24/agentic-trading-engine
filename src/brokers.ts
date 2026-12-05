import type {BrokerGatewaySession, BrokerKind, BrokerSessionMode} from './api/types'

/** Default paper capital for a FinFlock Broker account: ₹10,00,000. */
export const DEFAULT_ZERODHA_CAPITAL = 1_000_000
/** Largest starting capital the form accepts (₹1,000 crore); the Backend validates again. */
export const MAX_ZERODHA_CAPITAL = 10_000_000_000

export function sessionBroker(session?: Pick<BrokerGatewaySession, 'broker'> | null): BrokerKind {
  return session?.broker === 'ZERODHA' ? 'ZERODHA' : 'IBKR'
}

export function isZerodhaSession(session?: Pick<BrokerGatewaySession, 'broker'> | null) {
  return sessionBroker(session) === 'ZERODHA'
}

export function brokerLabel(broker: BrokerKind) {
  return broker === 'ZERODHA' ? 'Zerodha' : 'IBKR'
}

/** Statuses in which logging in again cannot help: the session works, or it is being removed. */
const ZERODHA_NO_LOGIN_STATUSES = new Set(['CONNECTED', 'STOPPING', 'DELETED'])

/**
 * Offer "Login with Zerodha" when the daily Kite login is due, and also whenever the session is not connected
 * (for example after a redeploy replaced its FinFlock container). Logging in again stores the token on the same
 * session and hands it to the container, so a stuck session is recovered without deleting it and its strategies.
 */
export function showZerodhaLogin(session?: Pick<BrokerGatewaySession, 'broker' | 'status' | 'needs_zerodha_login' | 'deleted_at'> | null) {
  if (!session || !isZerodhaSession(session) || session.deleted_at) return false
  return session.needs_zerodha_login === true || !ZERODHA_NO_LOGIN_STATUSES.has(String(session.status))
}

const IST_TIME = new Intl.DateTimeFormat('en-IN', {timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false})
const IST_DATE = new Intl.DateTimeFormat('en-IN', {timeZone: 'Asia/Kolkata', day: 'numeric', month: 'short'})

/** "valid until 06:00 IST (2 Dec)", "expired at 06:00 IST (1 Dec)" or "No token". */
export function zerodhaTokenExpiryLabel(expiresAt?: string | null, now: Date = new Date()) {
  if (!expiresAt) return 'No token'
  const expiry = new Date(expiresAt)
  if (Number.isNaN(expiry.getTime())) return 'Unknown'
  const time = IST_TIME.format(expiry)
  const date = IST_DATE.format(expiry)
  return expiry.getTime() > now.getTime() ? `valid until ${time} IST (${date})` : `expired at ${time} IST (${date})`
}

/** Digits of a rupee amount typed with or without separators: "10,00,000" → 1000000. Null when not a number. */
export function parseRupees(input: string): number | null {
  const normalized = input.replace(/[₹,\s]/g, '')
  if (!/^\d+(?:\.\d{0,2})?$/.test(normalized)) return null
  const value = Number(normalized)
  return Number.isFinite(value) ? value : null
}

/** Indian digit grouping without a currency symbol, for an editable field: 1000000 → "10,00,000". */
export function groupIndianDigits(value: number) {
  return new Intl.NumberFormat('en-IN', {maximumFractionDigits: 2}).format(value)
}

export interface ZerodhaSessionDraft {
  displayName: string
  mode: BrokerSessionMode
  initialCapital: string
}

export interface ZerodhaSessionPayload {
  display_name: string
  broker: 'ZERODHA'
  mode: BrokerSessionMode
  initial_capital: string | null
}

export function validateZerodhaSessionDraft(draft: ZerodhaSessionDraft) {
  const errors: Partial<Record<keyof ZerodhaSessionDraft, string>> = {}
  if (draft.displayName.trim().length > 128) errors.displayName = 'Display name must be at most 128 characters.'
  if (draft.mode !== 'paper' && draft.mode !== 'live') errors.mode = 'Choose paper or live.'
  if (draft.mode === 'paper') {
    const capital = parseRupees(draft.initialCapital)
    if (capital === null) errors.initialCapital = 'Enter the starting capital in rupees, for example 10,00,000.'
    else if (capital <= 0) errors.initialCapital = 'Starting capital must be more than ₹0.'
    else if (capital > MAX_ZERODHA_CAPITAL) errors.initialCapital = `Starting capital must be at most ₹${groupIndianDigits(MAX_ZERODHA_CAPITAL)}.`
  }
  return errors
}

export function buildZerodhaSessionPayload(draft: ZerodhaSessionDraft): ZerodhaSessionPayload {
  const capital = draft.mode === 'paper' ? parseRupees(draft.initialCapital) : null
  return {
    display_name: draft.displayName.trim() || `${draft.mode === 'live' ? 'Live' : 'Paper'} Zerodha`,
    broker: 'ZERODHA',
    mode: draft.mode,
    initial_capital: capital === null ? null : capital.toFixed(2),
  }
}

/** Signed rupee amount for "add / withdraw capital": "-50,000" → -50000. Null when not a non-zero number. */
export function parseCapitalAdjustment(input: string): number | null {
  const trimmed = input.trim()
  const negative = trimmed.startsWith('-')
  const value = parseRupees(negative ? trimmed.slice(1) : trimmed.replace(/^\+/, ''))
  if (value === null || value === 0) return null
  return negative ? -value : value
}
