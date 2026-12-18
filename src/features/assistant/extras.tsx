import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {AlertTriangle, ArrowUpRight, BookmarkPlus, Check, Flag} from 'lucide-react'
import {useState} from 'react'
import {Link} from 'react-router-dom'
import {formatIst} from '../intelligence/time'
import {reportAnswer, retireTaught, saveTeach, taughtQuery, type Answer, type HeadsUp, type TeachKind, type Understood} from './api'
import {useAssistant} from './store'

/** Teach: shows what was understood; saved only when the person presses Confirm. */
export function TeachCard({understood}: {understood: Understood}) {
  const queryClient = useQueryClient()
  const [text, setText] = useState(understood.text)
  const [kind, setKind] = useState<TeachKind>(understood.kind)
  const save = useMutation({
    mutationFn: () => saveTeach({text, kind, strategy_key: understood.strategy?.strategy_key ?? '', instance_id: understood.strategy?.instance_id ?? null}),
    onSuccess: () => void queryClient.invalidateQueries({queryKey: taughtQuery().queryKey}),
  })
  if (save.isSuccess) return <p className="as-saved" role="status"><Check aria-hidden="true" />Saved as {save.data.kind_label.toLowerCase()}. You can retire it any time.</p>
  return <section className="as-card as-teach" aria-label="What I understood">
    <header><b>What I understood</b></header>
    <label className="as-field"><span>Text</span><textarea value={text} maxLength={500} rows={2} onChange={(event) => setText(event.target.value)} /></label>
    <div className="as-choice" role="radiogroup" aria-label="Save it as">
      {understood.kinds.map((item) => <button key={item.kind} type="button" role="radio" aria-checked={kind === item.kind} className={kind === item.kind ? 'as-on' : ''}
        onClick={() => setKind(item.kind)}>{item.label}</button>)}
    </div>
    {understood.strategy && <p className="as-muted">About: {understood.strategy.name}</p>}
    <p className="as-muted">{kind === understood.kind ? understood.explain : kind === 'HOUSE_RULE' ? 'It will be shown before a strategy is switched on or changed, and in the morning insight.'
      : kind === 'IDEA' ? 'It stays an idea until the trade statistics support it.' : 'It will be used as background when the Assistant answers.'}</p>
    {save.isError && <p className="as-error" role="alert">{save.error.message}</p>}
    <button type="button" className="as-button" disabled={save.isPending || text.trim().length < 8} onClick={() => save.mutate()}>
      <BookmarkPlus aria-hidden="true" />{save.isPending ? 'Saving…' : 'Confirm'}</button>
  </section>
}

/** "This is wrong": keeps only this one answer, because the person asked, so the cause can be fixed. */
export function WrongButton({question, answer}: {question: string; answer: Answer}) {
  const page = useAssistant((state) => state.page)
  const [open, setOpen] = useState(false)
  const [note, setNote] = useState('')
  const send = useMutation({mutationFn: () => reportAnswer({question, answer, note, page})})
  if (send.isSuccess) return <p className="as-note">Thanks. This answer was saved so we can fix the cause.</p>
  if (!open) return <button type="button" className="as-quiet" onClick={() => setOpen(true)}><Flag aria-hidden="true" />This is wrong</button>
  return <div className="as-wrong">
    <label className="as-field"><span>What is wrong? (optional)</span><textarea value={note} maxLength={1000} rows={2} onChange={(event) => setNote(event.target.value)} /></label>
    <p className="as-muted">Only this question and answer are saved, nothing else from the chat.</p>
    {send.isError && <p className="as-error" role="alert">{send.error.message}</p>}
    <div className="as-row"><button type="button" className="as-button" disabled={send.isPending} onClick={() => send.mutate()}>Send report</button>
      <button type="button" className="as-quiet" onClick={() => setOpen(false)}>Cancel</button></div>
  </div>
}

export function HeadsUpMessage({item}: {item: HeadsUp}) {
  const send = useAssistant((state) => state.send)
  return <div className="as-headsup" role="status">
    <p><AlertTriangle aria-hidden="true" /><span><b>Heads-up</b> · {formatIst(item.at)}<br />{item.text}</span></p>
    <div className="as-row">
      <button type="button" className="as-button as-button-ghost" onClick={() => send(item.ask, item.context)}>Explain</button>
      <Link className="as-link" to={item.link}>Open<ArrowUpRight aria-hidden="true" /></Link>
    </div>
  </div>
}

/** Everything people taught, with Retire. Retired items stay listed with their reason. */
export function TaughtList() {
  const queryClient = useQueryClient()
  const taught = useQuery(taughtQuery())
  const retire = useMutation({mutationFn: (id: number) => retireTaught(id), onSuccess: () => void queryClient.invalidateQueries({queryKey: taughtQuery().queryKey})})
  if (taught.isLoading) return <p className="as-muted as-pad">Loading…</p>
  if (taught.isError) return <p className="as-error as-pad">Could not load what was taught.</p>
  const rows = taught.data ?? []
  return <div className="as-taught">
    <p className="as-muted">Write "Remember that …" in the chat to teach something new. It is saved only after you confirm.</p>
    {!rows.length && <p className="as-muted">Nothing taught yet.</p>}
    <ul className="as-rows">{rows.map((row) => <li key={row.id} className={row.status === 'RETIRED' ? 'as-retired' : ''}>
      <div><b>{row.kind_label}</b><span>{row.text}</span><small>{row.author} · {formatIst(row.created_at)}{row.status === 'RETIRED' ? ' · retired' : ''}</small></div>
      {row.status === 'ACTIVE' && <button type="button" className="as-quiet" disabled={retire.isPending} onClick={() => retire.mutate(row.id)} aria-label={`Retire: ${row.text}`}>Retire</button>}
    </li>)}</ul>
  </div>
}
