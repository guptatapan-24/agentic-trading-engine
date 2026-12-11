import {formatMoney, formatNumber} from '../../components/ui'

const finite = (value: unknown): number | null => {
  if (value === null || value === undefined || value === '') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

/** "+₹1,900.12" / "-₹2,188.51" / "—". Never adds across currencies: one value, one currency. */
export function signedMoney(value: unknown, currency = 'INR'): string {
  const number = finite(value)
  if (number === null) return '—'
  const text = formatMoney(number, currency || 'INR')
  return number > 0 ? `+${text}` : text
}

/** A 0–1 probability as "22%". */
export function pct(value: unknown, digits = 0): string {
  const number = finite(value)
  return number === null ? '—' : `${formatNumber(number * 100, digits)}%`
}

/** A number that is already a percentage, as "+0.41%" (signed) or "87.1%". */
export function pctValue(value: unknown, signed = false, digits = 2): string {
  const number = finite(value)
  if (number === null) return '—'
  return `${signed && number > 0 ? '+' : ''}${formatNumber(number, digits)}%`
}

export function signedNumber(value: unknown, digits = 2): string {
  const number = finite(value)
  if (number === null) return '—'
  return `${number > 0 ? '+' : ''}${formatNumber(number, digits)}`
}

export const toneOf = (value: unknown) => {
  const number = finite(value)
  return number === null || number === 0 ? '' : number > 0 ? 'positive-text' : 'negative-text'
}

export {finite}
