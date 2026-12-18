import {create} from 'zustand'
import {ask, type Answer, type AskPayload, type Card, type HeadsUp} from './api'

/** The conversation lives only in this browser tab's memory. A refresh, closing the tab, logging out or New chat ends it.
 *  Nothing here is written to localStorage or sent anywhere except the question being asked. */

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  text: string
  status: 'running' | 'done' | 'error' | 'stopped'
  steps: string[]
  cards: Card[]
  answer?: Answer
  error?: string
  question?: string   // for an assistant message: the question it answers (Retry asks it again)
  headsUp?: HeadsUp   // a message the Assistant brought without being asked
}

export interface Context {strategy?: number; trade?: number; run?: number}
interface WatchedBacktest {strategy: number; since: string; label: string}

interface AssistantState {
  messages: ChatMessage[]
  open: boolean
  wide: boolean
  running: boolean
  context: Context
  watching: WatchedBacktest | null
  readyRun: {run: number; strategy: number; label: string} | null
  page: string
  seen: string[]
  unread: boolean
  addHeadsUp: (items: HeadsUp[]) => void
  setOpen: (open: boolean) => void
  setWide: (wide: boolean) => void
  setPage: (page: string) => void
  send: (question: string, context?: Context) => void
  stop: () => void
  retry: (id: string) => void
  reset: () => void
  watch: (backtest: WatchedBacktest | null) => void
  backtestReady: (run: number, strategy: number, label: string) => void
}

let controller: AbortController | null = null
let counter = 0
const nextId = () => `m${Date.now().toString(36)}${(counter += 1)}`
const HISTORY = 6

/** What is being talked about, so that "that one" works: the page open now, then what the last answer looked at. */
export function contextFrom(page: string, cards: Card[], previous: Context): Context {
  const next: Context = {...previous}
  const strategy = page.match(/^\/strategies\/(\d+)/)
  const trade = page.match(/^\/intelligence\/episodes\/(\d+)/)
  if (strategy) next.strategy = Number(strategy[1])
  if (trade) next.trade = Number(trade[1])
  for (const card of cards) {
    if (card.kind === 'backtest' && card.data.run) next.run = Number(card.data.run)
    if (card.kind === 'prepare' && card.data.strategy_id) next.strategy = Number(card.data.strategy_id)
    if (card.kind === 'trade' && card.data.trade) next.trade = Number(card.data.trade)
    if (card.kind === 'positions' && card.data.trades?.length === 1) next.trade = Number(card.data.trades[0].trade)
    if (card.kind === 'strategies' && card.data.strategies?.length === 1) next.strategy = Number(card.data.strategies[0].id)
  }
  return next
}

function history(messages: ChatMessage[]): AskPayload['history'] {
  return messages.filter((m) => !m.headsUp && (m.status === 'done' || m.role === 'user')).slice(-HISTORY).map((m) => ({
    role: m.role, text: m.role === 'user' ? m.text : [m.answer?.answer, ...(m.answer?.blocks.map((b) => b.text) ?? [])].filter(Boolean).join(' ').slice(0, 1500),
  }))
}

export const useAssistant = create<AssistantState>((set, get) => {
  const patch = (id: string, change: (message: ChatMessage) => Partial<ChatMessage>) =>
    set((state) => ({messages: state.messages.map((m) => (m.id === id ? {...m, ...change(m)} : m))}))

  const run = (question: string, reply: string, context: Context) => {
    controller?.abort()
    controller = new AbortController()
    const signal = controller.signal
    const earlier = get().messages.filter((m) => m.id !== reply)
    const payload: AskPayload = {question, history: history(earlier.slice(0, -1)), page: get().page, context}
    set({running: true})
    void ask(payload, (event) => {
      if (signal.aborted) return
      if (event.type === 'status') patch(reply, (m) => ({steps: [...m.steps, event.text]}))
      else if (event.type === 'cards') patch(reply, (m) => ({cards: [...m.cards, ...event.cards]}))
      else if (event.type === 'answer') {
        const {type: _type, ...answer} = event
        patch(reply, () => ({answer, text: answer.answer, status: 'done'}))
      } else if (event.type === 'error') patch(reply, () => ({status: 'error', error: event.text, text: event.text}))
    }, signal).finally(() => {
      if (signal.aborted) return
      const message = get().messages.find((m) => m.id === reply)
      if (message?.status === 'running') patch(reply, () => ({status: 'error', error: 'No answer came back. Please try again.', text: 'No answer came back.'}))
      const done = get().messages.find((m) => m.id === reply)
      set((state) => ({running: false, context: contextFrom(state.page, done?.cards ?? [], state.context)}))
    })
  }

  return {
    messages: [], open: false, wide: false, running: false, context: {}, watching: null, readyRun: null, page: '/', seen: [], unread: false,
    setOpen: (open) => set(open ? {open, unread: false} : {open}),
    addHeadsUp: (items) => {
      const fresh = items.filter((item) => !get().seen.includes(item.id))
      if (!fresh.length) return
      set((state) => ({seen: [...state.seen, ...fresh.map((item) => item.id)], unread: !state.open,
        messages: [...state.messages, ...fresh.map((item) => ({id: nextId(), role: 'assistant' as const, text: item.text, status: 'done' as const, steps: [], cards: [], headsUp: item}))]}))
    },
    setWide: (wide) => set({wide}),
    setPage: (page) => set((state) => ({page, context: contextFrom(page, [], state.context)})),
    send: (question, context) => {
      const text = question.trim()
      if (!text) return
      if (get().running) { set({open: true}); return }  // one question at a time: a double click never pays twice
      const reply = nextId()
      const merged = {...get().context, ...(context ?? {})}
      set((state) => ({open: true, context: merged, messages: [...state.messages,
        {id: nextId(), role: 'user', text, status: 'done', steps: [], cards: []},
        {id: reply, role: 'assistant', text: '', status: 'running', steps: [], cards: [], question: text}]}))
      run(text, reply, merged)
    },
    stop: () => {
      controller?.abort()
      controller = null
      set((state) => ({running: false, messages: state.messages.map((m) => (m.status === 'running' ? {...m, status: 'stopped', text: m.text || 'Stopped.'} : m))}))
    },
    retry: (id) => {
      const message = get().messages.find((m) => m.id === id)
      if (!message?.question || get().running) return
      patch(id, () => ({status: 'running', steps: [], cards: [], answer: undefined, error: undefined, text: ''}))
      run(message.question, id, get().context)
    },
    reset: () => {
      controller?.abort()
      controller = null
      set({messages: [], running: false, context: contextFrom(get().page, [], {}), watching: null, readyRun: null})
    },
    watch: (watching) => set({watching, readyRun: null}),
    backtestReady: (run, strategy, label) => set({readyRun: {run, strategy, label}, watching: null}),
  }
})
