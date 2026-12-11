// IST formatting for the intelligence pages. The backend sends ISO-8601 UTC; the operator reads Indian time.
const ZONE = 'Asia/Kolkata'

function parts(date: Date, options: Intl.DateTimeFormatOptions) {
  const out: Record<string, string> = {}
  for (const part of new Intl.DateTimeFormat('en-US', {timeZone: ZONE, ...options}).formatToParts(date)) out[part.type] = part.value
  return out
}

function parse(iso?: string | null) {
  if (!iso) return null
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? null : date
}

/** "8 Dec, 10:21 AM" (or "10:21 AM" without the date). Empty input gives "—"; text that is not a date is shown as is. */
export function formatIst(iso?: string | null, withDate = true): string {
  if (!iso) return '—'
  const date = parse(iso)
  if (!date) return iso
  const p = parts(date, {day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', hour12: true})
  const time = `${p.hour}:${p.minute} ${(p.dayPeriod ?? '').toUpperCase()}`.trim()
  return withDate ? `${p.day} ${p.month}, ${time}` : time
}

/** Today's calendar date in IST as YYYY-MM-DD (toISOString would give the UTC date, wrong before 05:30 IST). */
export function todayIst(now: Date = new Date()): string {
  const p = parts(now, {year: 'numeric', month: '2-digit', day: '2-digit'})
  return `${p.year}-${p.month}-${p.day}`
}

/** "Thu 11 Dec 2026" for a YYYY-MM-DD calendar date. */
export function formatIstDay(day: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day)
  if (!match) return day
  // Noon UTC keeps the same calendar day in IST.
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]), 12))
  const p = parts(date, {weekday: 'short', day: 'numeric', month: 'short', year: 'numeric'})
  return `${p.weekday} ${p.day} ${p.month} ${p.year}`
}

/** "2026-12-11 13:25:00" in IST, for chart axes (Plotly treats such strings as wall-clock time). */
export function istWallClock(iso: string): string | null {
  const date = parse(iso)
  if (!date) return null
  const p = parts(date, {year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'})
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`
}
