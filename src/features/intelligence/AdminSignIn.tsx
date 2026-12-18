import {useEffect, useState, type FormEvent} from 'react'
import {useQuery, useQueryClient} from '@tanstack/react-query'
import {ShieldCheck, X} from 'lucide-react'
import {ADMIN_MONITOR_KEY, ADMIN_STATUS_KEY, adminQueries, adminSignIn, adminSignOut} from './admin'

const message = (error: unknown) => (error instanceof Error ? error.message : 'Something went wrong. Try again.')

/** "Sign in as admin" at the top of the Intelligence pages. Opens monitoring only; the terminal login is untouched. */
export function AdminSignIn() {
  const client = useQueryClient()
  const status = useQuery(adminQueries.status())
  const [open, setOpen] = useState(false)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const close = () => {
    setOpen(false)
    setPassword('')
    setError('')
  }

  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') close() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  if (!status.data?.available) return null

  const signIn = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      client.setQueryData(ADMIN_STATUS_KEY, await adminSignIn(username.trim(), password))
      close()
    } catch (failure) {
      setError(message(failure))
    } finally {
      setBusy(false)
    }
  }

  const signOut = async () => {
    setBusy(true)
    setError('')
    try {
      client.setQueryData(ADMIN_STATUS_KEY, await adminSignOut())
      client.removeQueries({queryKey: ADMIN_MONITOR_KEY})
    } catch (failure) {
      setError(message(failure))
    } finally {
      setBusy(false)
    }
  }

  if (status.data.signed_in) return <div className="intel-admin">
    {error && <span role="alert">{error}</span>}
    <span><ShieldCheck aria-hidden="true" />Admin</span>
    <button type="button" className="button-secondary" disabled={busy} onClick={() => void signOut()}>Sign out of admin</button>
  </div>

  return <div className="intel-admin">
    <button type="button" className="button-secondary" onClick={() => setOpen(true)}><ShieldCheck aria-hidden="true" />Sign in as admin</button>
    {open && <div className="dialog-layer" role="presentation">
      <form className="confirm-dialog intel-admin-dialog" role="dialog" aria-modal="true" aria-labelledby="intel-admin-title" onSubmit={(event) => void signIn(event)}>
        <header><ShieldCheck aria-hidden="true" /><div><h2 id="intel-admin-title">Sign in as admin</h2><p>For monitoring the Intelligence layer. This is separate from your terminal login.</p></div>
          <button type="button" className="icon-button" aria-label="Close admin sign-in" onClick={close}><X /></button></header>
        <label>Admin name<input value={username} autoComplete="off" autoFocus required onChange={(event) => setUsername(event.target.value)} /></label>
        <label>Admin password<input type="password" value={password} autoComplete="off" required onChange={(event) => setPassword(event.target.value)} /></label>
        {error && <p className="intel-admin-error" role="alert">{error}</p>}
        <footer><button type="button" className="button-secondary" onClick={close}>Cancel</button>
          <button type="submit" className="button-primary" disabled={busy || !username.trim() || !password}>{busy ? 'Signing in…' : 'Sign in'}</button></footer>
      </form>
    </div>}
  </div>
}
