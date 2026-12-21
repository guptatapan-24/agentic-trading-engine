import {AssistantRuntimeProvider, ComposerPrimitive, ThreadPrimitive, useExternalStoreRuntime, type AppendMessage, type ThreadMessageLike} from '@assistant-ui/react'
import {useQuery} from '@tanstack/react-query'
import {ArrowUp, ArrowUpRight, BookOpen, Loader2, Maximize2, Minimize2, RotateCcw, Sparkles, Square, SquarePen, X} from 'lucide-react'
import {useEffect, useRef, useState} from 'react'
import {Link, useNavigate} from 'react-router-dom'
import {assistantStatusQuery} from './api'
import {FactCard} from './cards'
import {TaughtList, TeachCard, WrongButton} from './extras'
import {useAssistant, type ChatMessage} from './store'

const FALLBACK_STARTERS = ['What needs my attention today?', 'Why did no strategy trade today?', 'What are we holding right now?', 'What is TQS?']

function convert(message: ChatMessage): ThreadMessageLike {
  if (message.role === 'user') return {id: message.id, role: 'user', content: message.text}
  const status = message.status === 'running' ? {type: 'running' as const}
    : message.status === 'done' ? {type: 'complete' as const, reason: 'stop' as const}
      : {type: 'incomplete' as const, reason: message.status === 'stopped' ? 'cancelled' as const : 'error' as const}
  return {id: message.id, role: 'assistant', content: message.text || ' ', status}
}

function textOf(message: AppendMessage) {
  return message.content.map((part) => (part.type === 'text' ? part.text : '')).join('\n').trim()
}

function UserBubble({message}: {message: ChatMessage}) {
  return <div className="as-user"><p>{message.text}</p></div>
}

function Reply({message, last}: {message: ChatMessage; last: boolean}) {
  const send = useAssistant((state) => state.send)
  const retry = useAssistant((state) => state.retry)
  const running = useAssistant((state) => state.running)
  const answer = message.answer
  const titles = Object.fromEntries(message.cards.map((card) => [card.id, card.title]))
  return <div className="as-reply" aria-busy={message.status === 'running'}>
    {message.status === 'running' && <p className="as-working" role="status"><Loader2 className="spin" aria-hidden="true" />{message.steps[message.steps.length - 1] ?? 'Thinking'}…</p>}
    {answer && <p className="as-answer">{answer.answer}</p>}
    {message.status === 'error' && <p className="as-error" role="alert">{message.error}</p>}
    {message.status === 'stopped' && <p className="as-muted">Stopped.</p>}
    {answer?.blocks.map((block, i) => <div key={i} className="as-block">{block.title && <h4 className="as-block-title">{block.title}</h4>}<p>{block.text}</p>
      {block.sources.length > 0 && <small className="as-cites">From {block.sources.map((id) => titles[id] ?? id).join(', ')}</small>}</div>)}
    {answer?.suggestions && answer.suggestions.length > 0 && <section className="as-suggest" aria-label="Worth considering">
      <h4 className="as-block-title">Worth considering</h4>
      <ul>{answer.suggestions.map((item, i) => <li key={i}>{item.text}</li>)}</ul>
      <small className="as-cites">Ideas to test on paper or in a backtest, not instructions.</small>
    </section>}
    {message.cards.length > 0 && <div className="as-cards">{message.cards.map((card) => <FactCard key={card.id} card={card} />)}</div>}
    {answer && answer.missing.length > 0 && <p className="as-muted as-missing">Not on record: {answer.missing.map((m) => m.replace(/[.\s]+$/, '')).join('; ')}.</p>}
    {answer?.open && <Link className="as-button as-button-ghost" to={answer.open.link}>{answer.open.label}<ArrowUpRight aria-hidden="true" /></Link>}
    {answer?.teach && <TeachCard understood={answer.teach} />}
    {answer && !answer.ai && message.cards.length > 0 && <p className="as-note">Shown from the records, without AI wording.</p>}
    {answer && !answer.teach && message.question && message.status === 'done' && !running && <WrongButton question={message.question} answer={answer} />}
    {last && answer && answer.followups.length > 0 && !running && <div className="as-followups">{answer.followups.map((q) => <button key={q} type="button" onClick={() => send(q)}>{q}</button>)}</div>}
    {last && !running && (message.status === 'error' || message.status === 'stopped' || answer?.partial) &&
      <button type="button" className="as-button as-button-ghost" onClick={() => retry(message.id)}><RotateCcw aria-hidden="true" />Try again</button>}
  </div>
}

function Starters() {
  const status = useQuery(assistantStatusQuery())
  const send = useAssistant((state) => state.send)
  return <div className="as-empty">
    <Sparkles aria-hidden="true" />
    <h3>Ask about our trading system</h3>
    <p>Strategies, trades, the market, forecasts, backtests and pages. Answers come from our records.</p>
    <div className="as-followups">{(status.data?.starters ?? FALLBACK_STARTERS).map((q) => <button key={q} type="button" onClick={() => send(q)}>{q}</button>)}</div>
  </div>
}

/** Opens the page an answer asked for ("open", "show me"), once per answer. */
function useGoTo(messages: ChatMessage[]) {
  const navigate = useNavigate()
  const done = useRef(new Set<string>())
  useEffect(() => {
    const last = messages[messages.length - 1]
    if (last?.answer?.go && last.answer.open && !done.current.has(last.id)) {
      done.current.add(last.id)
      navigate(last.answer.open.link)
    }
  }, [messages, navigate])
}

export default function AssistantPanel() {
  const {messages, running, wide, readyRun} = useAssistant()
  const {send, stop, reset, setOpen, setWide} = useAssistant.getState()
  useGoTo(messages)
  const runtime = useExternalStoreRuntime<ChatMessage>({
    messages, isRunning: running, convertMessage: convert,
    onNew: async (message) => send(textOf(message)),
    onCancel: async () => stop(),
  })
  const status = useQuery(assistantStatusQuery())
  const lastAssistant = [...messages].reverse().find((m) => m.role === 'assistant')?.id
  const [showTaught, setShowTaught] = useState(false)

  useEffect(() => {
    const close = (event: KeyboardEvent) => { if (event.key === 'Escape' && !wide) setOpen(false) }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [setOpen, wide])

  return <AssistantRuntimeProvider runtime={runtime}>
    <aside className={`as-panel ${wide ? 'as-wide' : ''}`} aria-label="Assistant">
      <header className="as-head">
        <div><Sparkles aria-hidden="true" /><b>Assistant</b>{status.data && !status.data.ai && <span className="as-chip">facts only</span>}</div>
        <div>
          <button type="button" className={`icon-button ${showTaught ? 'as-pressed' : ''}`} onClick={() => setShowTaught(!showTaught)} aria-pressed={showTaught} aria-label="What I was taught" title="What I was taught"><BookOpen /></button>
          <button type="button" className="icon-button" onClick={() => { setShowTaught(false); reset() }} aria-label="New chat" title="New chat"><SquarePen /></button>
          <button type="button" className="icon-button" onClick={() => setWide(!wide)} aria-label={wide ? 'Make smaller' : 'Make larger'} title={wide ? 'Make smaller' : 'Make larger'}>{wide ? <Minimize2 /> : <Maximize2 />}</button>
          <button type="button" className="icon-button" onClick={() => setOpen(false)} aria-label="Close the Assistant" title="Close"><X /></button>
        </div>
      </header>
      {status.isError ? <p className="as-error as-pad">The Assistant is switched off on this server.</p> : showTaught ? <TaughtList /> : <ThreadPrimitive.Root className="as-thread">
        <ThreadPrimitive.Viewport className="as-viewport">
          {messages.length === 0 && <Starters />}
          <ThreadPrimitive.Messages>{({message}) => {
            const mine = messages.find((m) => m.id === message.id)
            if (!mine) return null
            return mine.role === 'user' ? <UserBubble message={mine} /> : <Reply message={mine} last={mine.id === lastAssistant} />
          }}</ThreadPrimitive.Messages>
          {readyRun && !running && <div className="as-ready" role="status"><b>Backtest ready</b><span>{readyRun.label}</span>
            <button type="button" className="as-button" onClick={() => send('Explain this backtest result', {run: readyRun.run, strategy: readyRun.strategy})}>Explain this result</button></div>}
        </ThreadPrimitive.Viewport>
        <ComposerPrimitive.Root className="as-composer">
          <ComposerPrimitive.Input className="as-input" placeholder="Ask about strategies, trades, the market…" aria-label="Your question" maxLength={1000} rows={1} autoFocus />
          {running
            ? <ComposerPrimitive.Cancel className="as-send" aria-label="Stop"><Square /></ComposerPrimitive.Cancel>
            : <ComposerPrimitive.Send className="as-send" aria-label="Send"><ArrowUp /></ComposerPrimitive.Send>}
        </ComposerPrimitive.Root>
      </ThreadPrimitive.Root>}
      <p className="as-foot">From our records. Not investment advice. Chats are not saved.</p>
    </aside>
  </AssistantRuntimeProvider>
}
