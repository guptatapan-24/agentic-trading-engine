import {useQuery} from '@tanstack/react-query'
import {MessageCircleQuestion, Sparkles} from 'lucide-react'
import {lazy, Suspense, useEffect} from 'react'
import {useLocation} from 'react-router-dom'
import {backtestQueries} from '../backtest/queries'
import {assistantStatusQuery, headsUpQuery} from './api'
import {useAssistant, type Context} from './store'
import './assistant.css'

const AssistantPanel = lazy(() => import('./AssistantPanel'))

/** Waits for the backtest the person was sent to run, then offers "Explain this result". Never starts one. */
function BacktestWatcher() {
  const watching = useAssistant((state) => state.watching)
  const backtestReady = useAssistant((state) => state.backtestReady)
  const runs = useQuery({...backtestQueries.runs(watching?.strategy ?? 0), enabled: Boolean(watching), refetchInterval: watching ? 5_000 : false})
  useEffect(() => {
    if (!watching || !runs.data) return
    const finished = runs.data.find((run) => run.kind === 'MANUAL' && run.status === 'DONE' && run.created_at >= watching.since)
    if (finished) backtestReady(finished.id, watching.strategy, watching.label)
  }, [runs.data, watching, backtestReady])
  return null
}

/** Brings serious alerts into the chat without being asked. Each one once per browser tab; nothing is stored. */
function HeadsUpWatcher() {
  const items = useQuery(headsUpQuery())
  const addHeadsUp = useAssistant((state) => state.addHeadsUp)
  useEffect(() => { if (items.data?.length) addHeadsUp(items.data) }, [items.data, addHeadsUp])
  return null
}

/** Mounted once in the app shell, so the chat stays open and keeps its memory while pages change. */
export function Assistant() {
  const location = useLocation()
  const status = useQuery(assistantStatusQuery())
  const open = useAssistant((state) => state.open)
  const setOpen = useAssistant((state) => state.setOpen)
  const unread = useAssistant((state) => state.unread)
  const setPage = useAssistant((state) => state.setPage)
  useEffect(() => setPage(location.pathname + location.search), [location.pathname, location.search, setPage])
  if (!status.data?.enabled) return null
  return <>
    <BacktestWatcher />
    <HeadsUpWatcher />
    {!open && <button type="button" className="as-launcher" onClick={() => setOpen(true)} aria-label={unread ? 'Open the Assistant (new heads-up)' : 'Open the Assistant'}><Sparkles aria-hidden="true" /><span>Ask</span>{unread && <i className="as-dot" aria-hidden="true" />}</button>}
    {open && <Suspense fallback={<aside className="as-panel" aria-label="Assistant" aria-busy="true" />}><AssistantPanel /></Suspense>}
  </>
}

/** "Ask about this" on any card: opens the chat with that question. */
export function AskButton({question, context, label = 'Ask about this', onAsk}: {question: string; context?: Context; label?: string; onAsk?: () => void}) {
  const status = useQuery(assistantStatusQuery())
  const send = useAssistant((state) => state.send)
  if (!status.data?.enabled) return null
  return <button type="button" className="as-ask" onClick={() => { onAsk?.(); send(question, context) }}><MessageCircleQuestion aria-hidden="true" />{label}</button>
}
