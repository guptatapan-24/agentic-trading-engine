// Formatting shared by the Weekly CAGR page and its benchmark panels. Fractions are plain numbers (0.012 = 1.2%).
import type {Num} from './types'

export const pct = (v: Num | undefined, digits = 2) => (v === null || v === undefined || Number.isNaN(v) ? '—' : `${(v * 100).toFixed(digits)}%`)
export const pp = (v: Num | undefined) => (v === null || v === undefined ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(2)} pp`)
export const num = (v: Num | undefined, digits = 2) => (v === null || v === undefined ? '—' : v.toFixed(digits))
export const level = (v: Num | undefined) => (v === null || v === undefined ? '—' : v.toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2}))
export function money(v: Num | undefined, currency = 'INR') {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  const sign = v < 0 ? '-' : ''
  return `${sign}${currency === 'INR' ? '₹' : `${currency} `}${Math.abs(v).toLocaleString('en-IN', {maximumFractionDigits: 2})}`
}
export const tone = (v: Num | undefined) => (v === null || v === undefined ? 'sc-grey' : v > 0 ? 'sc-pos' : v < 0 ? 'sc-neg' : '')

/** CSV text from rows (RFC 4180 quoting); nested values are written as JSON. */
export function toCsv(rows: Record<string, unknown>[]): string {
  const cols = Array.from(rows.reduce((s, r) => { Object.keys(r).forEach((k) => s.add(k)); return s }, new Set<string>()))
  const cell = (v: unknown) => {
    if (v === null || v === undefined) return ''
    const t = typeof v === 'object' ? JSON.stringify(v) : String(v)
    return /[",\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t
  }
  return [cols.join(','), ...rows.map((r) => cols.map((c) => cell(r[c])).join(','))].join('\n') + '\n'
}

/** Flatten {a: {b: 1}} to {"a.b": 1} (the notebook's json_normalize for the strategy CSV). */
export function flatten(o: Record<string, unknown>, prefix = ''): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(o)) {
    const key = prefix ? `${prefix}.${k}` : k
    if (v && typeof v === 'object' && !Array.isArray(v)) Object.assign(out, flatten(v as Record<string, unknown>, key))
    else out[key] = v
  }
  return out
}

export function download(name: string, text: string, type = 'text/csv') {
  if (typeof URL.createObjectURL !== 'function') return
  const url = URL.createObjectURL(new Blob([text], {type}))
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
