import {useState, type FormEvent} from 'react'
import {useQuery, useQueryClient} from '@tanstack/react-query'
import {Activity, BrainCircuit, Filter, Gauge, Globe2, LineChart, ShieldCheck, Server} from 'lucide-react'
import {Navigate, useLocation, useNavigate} from 'react-router-dom'
import {ApiError} from '../../api/client'
import {authSessionQuery, logIn, signUp} from './session'

type Mode = 'login' | 'signup'

const features = [
  {icon: Filter, title: 'Strategy Engine', text: 'Several option strategies run side by side on one 5-minute schedule, each with its own entry rules, exits and risk limits.'},
  {icon: LineChart, title: 'Profit Engine', text: 'Every candidate is priced at executable bid/ask, charged real costs and sized to its max loss. Only positive net expected value trades.'},
  {icon: Globe2, title: 'Macro Regime', text: 'Volatility, trend and event risk decide when a strategy may trade and how cautious it should be.'},
  {icon: BrainCircuit, title: 'Intelligence Layer', text: 'Reviews every closed trade, keeps lessons with their sample size, and writes a report for each market session.'},
  {icon: ShieldCheck, title: 'Risk & Exit Gate', text: 'Margin checks, max-loss limits, an exit gate and a kill switch watch every open position.'},
  {icon: Server, title: 'IBKR Execution', text: 'Paper and live trading through isolated IBKR gateways, reconciled with the broker after every fill.'},
]

function fieldErrors(error: unknown): Record<string, string[]> {
  if (error instanceof ApiError && error.details && typeof error.details === 'object') return error.details as Record<string, string[]>
  return {}
}

export function LoginPage() {
  const location = useLocation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const session = useQuery(authSessionQuery())
  const [mode, setMode] = useState<Mode>('login')
  const [username, setUsername] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [localError, setLocalError] = useState('')

  const from = (location.state as {from?: string} | null)?.from
  const target = from && from !== '/login' ? from : '/dashboard'
  if (session.data?.is_authenticated) return <Navigate to={target} replace />

  const switchMode = (next: Mode) => {
    setMode(next)
    setError(null)
    setLocalError('')
    setPassword('')
    setConfirm('')
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setError(null)
    setLocalError('')
    if (mode === 'signup' && password !== confirm) {
      setLocalError('The two passwords do not match.')
      return
    }
    setBusy(true)
    try {
      const result = mode === 'login' ? await logIn(username.trim(), password) : await signUp(username.trim(), email.trim(), password)
      queryClient.setQueryData(['auth-session'], result)
      await queryClient.invalidateQueries({predicate: (query) => query.queryKey[0] !== 'auth-session'})
      navigate(target, {replace: true})
    } catch (caught) {
      setError(caught)
    } finally {
      setBusy(false)
    }
  }

  const errors = fieldErrors(error)
  const message = localError || (error instanceof Error ? error.message : '')

  return (
    <div className="auth-page">
      <section className="auth-panel" aria-label={mode === 'login' ? 'Log in' : 'Sign up'}>
        <div className="auth-brand"><div className="brand-mark"><Gauge /></div><div><strong>Finflock</strong><span>Trading Station</span></div></div>
        <div className="auth-card">
          <h1>{mode === 'login' ? 'Welcome back' : 'Create your account'}</h1>
          <p className="auth-subtitle">{mode === 'login' ? 'Log in to open the trading station.' : 'Sign up to get access to the trading station.'}</p>
          <div className="auth-tabs" role="tablist">
            <button type="button" role="tab" aria-selected={mode === 'login'} className={mode === 'login' ? 'active' : ''} onClick={() => switchMode('login')}>Log in</button>
            <button type="button" role="tab" aria-selected={mode === 'signup'} className={mode === 'signup' ? 'active' : ''} onClick={() => switchMode('signup')}>Sign up</button>
          </div>
          <form onSubmit={submit} noValidate>
            <label className="auth-field"><span>Username</span>
              <input autoComplete="username" value={username} onChange={(event) => setUsername(event.target.value)} required autoFocus />
              {errors.username?.map((item) => <em key={item}>{item}</em>)}
            </label>
            {mode === 'signup' && <label className="auth-field"><span>Email <small>(optional)</small></span>
              <input type="email" autoComplete="email" value={email} onChange={(event) => setEmail(event.target.value)} />
              {errors.email?.map((item) => <em key={item}>{item}</em>)}
            </label>}
            <label className="auth-field"><span>Password</span>
              <input type="password" autoComplete={mode === 'login' ? 'current-password' : 'new-password'} value={password} onChange={(event) => setPassword(event.target.value)} required />
              {errors.password?.map((item) => <em key={item}>{item}</em>)}
            </label>
            {mode === 'signup' && <label className="auth-field"><span>Confirm password</span>
              <input type="password" autoComplete="new-password" value={confirm} onChange={(event) => setConfirm(event.target.value)} required />
            </label>}
            {message && <div className="auth-error" role="alert">{message}</div>}
            <button className="button-primary auth-submit" type="submit" disabled={busy || !username.trim() || !password}>
              {busy ? 'Please wait…' : mode === 'login' ? 'Log in' : 'Create account'}
            </button>
          </form>
          <p className="auth-switch">{mode === 'login' ? 'New here? ' : 'Already have an account? '}
            <button type="button" onClick={() => switchMode(mode === 'login' ? 'signup' : 'login')}>{mode === 'login' ? 'Create an account' : 'Log in'}</button>
          </p>
        </div>
        <p className="auth-footnote"><Activity /> Session-routed trading. Paper before live.</p>
      </section>
      <section className="auth-showcase" aria-label="Finflock Trading Station features">
        <div className="auth-showcase-inner">
          <span className="auth-eyebrow">Systematic options trading</span>
          <h2>Finflock Trading Station</h2>
          <p className="auth-lead">One workspace for strategy selection, execution, risk and post-trade learning, connected to Interactive Brokers.</p>
          <div className="auth-features">
            {features.map(({icon: Icon, title, text}) => (
              <article className="auth-feature" key={title}>
                <div className="auth-feature-icon"><Icon /></div>
                <div><h3>{title}</h3><p>{text}</p></div>
              </article>
            ))}
          </div>
          <div className="auth-flow" aria-label="How a trade flows">
            {['Market data', 'Regime', 'Strategy', 'Net EV & sizing', 'Risk gate', 'IBKR', 'Review'].map((step, index, all) => (
              <span key={step}><b>{step}</b>{index < all.length - 1 && <i>→</i>}</span>
            ))}
          </div>
        </div>
      </section>
    </div>
  )
}
