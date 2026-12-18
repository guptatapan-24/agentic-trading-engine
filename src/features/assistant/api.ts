import {API_BASE_URL, mutationOptions, request} from '../../api/client'

export type CardKind = 'status' | 'strategies' | 'positions' | 'trades' | 'trade' | 'orders' | 'path' | 'market' | 'range' | 'fit' | 'ideas'
  | 'performance' | 'backtests' | 'backtest' | 'prepare' | 'events' | 'learning'

export interface Card {
  id: string
  kind: CardKind | string
  lookup: string
  title: string
  as_of: string
  source: string
  link: string
  data: Record<string, any>  // eslint-disable-line @typescript-eslint/no-explicit-any -- shapes differ per lookup; each card reads its own
}

export interface Source {id: string; title: string; link: string; as_of: string}

export interface Answer {
  answer: string
  blocks: {text: string; sources: string[]}[]
  followups: string[]
  missing: string[]
  open: {link: string; label: string} | null
  go: boolean
  ai: boolean
  partial?: boolean
  sources: Source[]
  teach?: Understood
}

export type ChatEvent =
  | {type: 'status'; text: string}
  | {type: 'cards'; cards: Card[]}
  | ({type: 'answer'} & Answer)
  | {type: 'error'; code: string; text: string}
  | {type: 'done'}

export interface AskPayload {
  question: string
  history: {role: 'user' | 'assistant'; text: string}[]
  page: string
  context: {strategy?: number; trade?: number; run?: number}
}

export interface AssistantStatus {enabled: boolean; ai: boolean; forecasts: boolean; starters: string[]}

export const assistantStatusQuery = () => ({
  queryKey: ['intelligence', 'assistant', 'status'],
  queryFn: () => request<AssistantStatus>('intelligence/assistant/'),
  staleTime: 5 * 60_000,
  retry: false,
})

function csrf() {
  const token = document.cookie.split(';').map((item) => item.trim()).find((item) => item.startsWith('csrftoken='))?.slice('csrftoken='.length)
  return token ? decodeURIComponent(token) : ''
}

/** Sends one question and calls `onEvent` for every line the server streams. Resolves when the answer is complete. */
export async function ask(payload: AskPayload, onEvent: (event: ChatEvent) => void, signal: AbortSignal) {
  let response: Response
  try {
    response = await fetch(`${API_BASE_URL}/intelligence/assistant/chat/`, {
      method: 'POST', credentials: 'include', signal, body: JSON.stringify(payload),
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf(), Accept: 'application/x-ndjson'},
    })
  } catch (error) {
    if (signal.aborted) return
    onEvent({type: 'error', code: 'NETWORK_ERROR', text: 'The server could not be reached. Check the connection and try again.'})
    return
  }
  if (!response.ok || !response.body) {
    let text = 'The Assistant could not answer right now. Please try again.'
    try {
      const body = await response.json()
      if (body?.error?.message) text = body.error.message
    } catch { /* keep the plain message */ }
    onEvent({type: 'error', code: String(response.status), text})
    return
  }
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  const flush = (line: string) => {
    if (!line.trim()) return
    try { onEvent(JSON.parse(line) as ChatEvent) } catch { /* a broken line is skipped, the rest still arrives */ }
  }
  try {
    for (;;) {
      const {value, done} = await reader.read()
      if (done) break
      buffer += decoder.decode(value, {stream: true})
      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''
      lines.forEach(flush)
    }
    flush(buffer + decoder.decode())
  } catch {
    if (!signal.aborted) onEvent({type: 'error', code: 'STREAM_BROKEN', text: 'The connection broke while answering. Please try again.'})
  }
}

// ---- Teach, "This is wrong", heads-up -------------------------------------------------------------------------------------
export type TeachKind = 'HOUSE_RULE' | 'IDEA' | 'FACT'
export interface Understood {
  text: string
  kind: TeachKind
  kind_label: string
  strategy: {instance_id: number | null; strategy_key: string; name: string} | null
  testable: boolean
  kinds: {kind: TeachKind; label: string}[]
  explain: string
}
export interface Taught {id: number; kind: TeachKind; kind_label: string; text: string; strategy_key: string; author: string; status: 'ACTIVE' | 'RETIRED'; created_at: string; retired_reason: string}
export interface HeadsUp {id: string; level: string; at: string; text: string; link: string; ask: string; context: {strategy?: number; trade?: number}}

export const taughtQuery = () => ({queryKey: ['intelligence', 'assistant', 'taught'], queryFn: () => request<Taught[]>('intelligence/assistant/teach/')})
export const headsUpQuery = () => ({queryKey: ['intelligence', 'assistant', 'heads-up'], queryFn: () => request<HeadsUp[]>('intelligence/assistant/heads-up/'),
  refetchInterval: 60_000, retry: false})

export function previewTeach(text: string) {
  return request<Understood>('intelligence/assistant/teach/preview/', {method: 'POST', body: JSON.stringify({text})})
}
export function saveTeach(item: {text: string; kind: TeachKind; strategy_key?: string; instance_id?: number | null}) {
  return request<Taught>('intelligence/assistant/teach/', mutationOptions('POST', item, true))
}
export function retireTaught(id: number, reason = '') {
  return request<Taught>(`intelligence/assistant/teach/${id}/`, mutationOptions('POST', {retire: true, reason}, true))
}
export function reportAnswer(body: {question: string; answer: Answer; note: string; page: string}) {
  return request<{id: number}>('intelligence/assistant/report/', mutationOptions('POST', body, true))
}
