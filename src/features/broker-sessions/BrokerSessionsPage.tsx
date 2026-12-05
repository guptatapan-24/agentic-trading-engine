import {useCallback, useEffect, useMemo, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {useSearchParams} from 'react-router-dom'
import {ExternalLink, KeyRound, LogIn, Plus, RefreshCw, Trash2, X} from 'lucide-react'
import {queries} from '../../api/queries'
import {mutationOptions, request} from '../../api/client'
import type {BrokerGatewaySession, BrokerKind, BrokerSessionAccount, BrokerSessionMode} from '../../api/types'
import {ConfirmActionDialog, EmptyState, ErrorState, PageHeader, StatusBadge} from '../../components/ui'
import {formatDateTime, formatInr, formatMoney} from '../../components/ui/format'
import {usePreferencesStore} from '../../stores/preferences'
import {
  DEFAULT_ZERODHA_CAPITAL,
  brokerLabel,
  buildZerodhaSessionPayload,
  groupIndianDigits,
  parseRupees,
  sessionBroker,
  showZerodhaLogin,
  validateZerodhaSessionDraft,
  zerodhaTokenExpiryLabel,
  type ZerodhaSessionPayload,
} from '../../brokers'
import {useZerodhaLogin} from './useZerodhaLogin'

interface IbkrStartPayload {display_name: string; broker: 'IBKR'; username: string; password: string; mode: BrokerSessionMode; market_data_subscription: boolean}
type StartPayload = IbkrStartPayload | ZerodhaSessionPayload

// IBKR serves real-time data to a subscribed login even when delayed is
// requested, and the backend accepts only the declared type, so the answer
// must match the login's entitlement. A live Gateway never runs on delayed data.
function MarketDataSubscriptionField({name,mode,value,onChange}:{name:string;mode:BrokerSessionMode;value:boolean|null;onChange:(value:boolean)=>void}) {
  return <fieldset className="mode-control market-data-control">
    <legend>Does this IBKR login have market-data subscriptions?</legend>
    <label><input type="radio" name={name} checked={value===true} required onChange={()=>onChange(true)} />Yes, use real-time data</label>
    <label><input type="radio" name={name} checked={value===false} disabled={mode==='live'} onChange={()=>onChange(false)} />No, use delayed data</label>
    {mode==='live'&&<span className="field-hint">Live sessions require real-time subscriptions.</span>}
  </fieldset>
}

export function ZerodhaSessionForm({pending,allowLiveTrading,onSubmit}:{pending:boolean;allowLiveTrading:boolean;onSubmit:(payload:ZerodhaSessionPayload)=>void}) {
  const [displayName,setDisplayName]=useState('')
  const [mode,setMode]=useState<BrokerSessionMode>('paper')
  const [initialCapital,setInitialCapital]=useState(groupIndianDigits(DEFAULT_ZERODHA_CAPITAL))
  const [touched,setTouched]=useState(false)
  const draft={displayName,mode,initialCapital}
  const errors=validateZerodhaSessionDraft(draft)
  const invalid=Object.keys(errors).length>0
  const submit=(event:React.FormEvent)=>{event.preventDefault();setTouched(true);if(!invalid&&!pending)onSubmit(buildZerodhaSessionPayload(draft))}
  return <form className="form-grid session-start-form" onSubmit={submit} noValidate aria-label="Start a Zerodha session">
    <label>Display name<input aria-label="Display name" value={displayName} maxLength={128} onChange={(event)=>setDisplayName(event.target.value)} placeholder="Zerodha paper" /></label>
    <fieldset className="mode-control"><legend>Trading mode</legend><label><input type="radio" name="zerodha-mode" value="paper" checked={mode==='paper'} onChange={()=>setMode('paper')} />Paper</label><label><input type="radio" name="zerodha-mode" value="live" checked={mode==='live'} onChange={()=>setMode('live')} />Live</label></fieldset>
    {mode==='paper'?<label>Starting virtual capital (₹)
      <input aria-label="Starting virtual capital" inputMode="decimal" value={initialCapital} aria-invalid={Boolean(touched&&errors.initialCapital)}
        onChange={(event)=>{setInitialCapital(event.target.value);setTouched(true)}}
        onBlur={()=>{const value=parseRupees(initialCapital);if(value!==null)setInitialCapital(groupIndianDigits(value))}} />
      {touched&&errors.initialCapital?<span className="field-error">{errors.initialCapital}</span>:<span className="field-help">FinFlock Broker paper account in INR. Default ₹10,00,000.</span>}
    </label>:<div className="inline-warning" role="alert"><div><strong>Live uses real money.</strong><p>Orders go to your Zerodha account through Kite. The Backend must have ALLOW_LIVE_TRADING turned on{allowLiveTrading?'.':'; it is currently off, so live orders will be refused.'}</p></div></div>}
    <button className="button-primary form-submit" type="submit" disabled={pending||(touched&&invalid)}>{pending?'Starting…':'Start session'}</button>
  </form>
}

function Snackbar({severity,message,onClose}:{severity:'success'|'error';message:string;onClose:()=>void}) {
  useEffect(()=>{const timer=window.setTimeout(onClose,8000);return()=>window.clearTimeout(timer)},[message,onClose])
  return <div className={`snackbar snackbar-${severity}`} role={severity==='error'?'alert':'status'}><span>{message}</span><button type="button" className="icon-button" aria-label="Dismiss notification" onClick={onClose}><X /></button></div>
}

export function BrokerSessionsPage() {
  const queryClient=useQueryClient()
  const [searchParams,setSearchParams]=useSearchParams()
  const sessions=useQuery(queries.brokerSessions())
  const system=useQuery(queries.system())
  const selectedSessionId=usePreferencesStore((state)=>state.selectedSessionId)
  const selectedAccountId=usePreferencesStore((state)=>state.selectedAccountId)
  const setSelectedSession=usePreferencesStore((state)=>state.setSelectedSession)
  const setSelectedAccount=usePreferencesStore((state)=>state.setSelectedAccount)
  const setSelectedPortfolio=usePreferencesStore((state)=>state.setSelectedPortfolio)
  const [broker,setBroker]=useState<BrokerKind>('ZERODHA')
  const [displayName,setDisplayName]=useState('')
  const [username,setUsername]=useState('')
  const [password,setPassword]=useState('')
  const [mode,setMode]=useState<BrokerSessionMode>('paper')
  const [marketDataSubscription,setMarketDataSubscription]=useState<boolean|null>(null)
  const [credentialsFor,setCredentialsFor]=useState<string|null>(null)
  const [replacementUsername,setReplacementUsername]=useState('')
  const [replacementPassword,setReplacementPassword]=useState('')
  const [replacementSubscription,setReplacementSubscription]=useState<boolean|null>(null)
  const [deleteTarget,setDeleteTarget]=useState<BrokerGatewaySession|null>(null)
  const [notice,setNotice]=useState<{severity:'success'|'error';message:string}|null>(null)
  const activeSession=(sessions.data||[]).find((item)=>item.id===selectedSessionId)||(sessions.data||[])[0]||null
  const accounts=useQuery(queries.brokerSessionAccounts(activeSession?.id))
  const brokerDeployment=system.data?.broker_deployment
  const managedGatewayAvailable=Boolean(brokerDeployment&&(brokerDeployment.available??brokerDeployment.ready))
  const zerodhaLogin=useZerodhaLogin()
  const dismissNotice=useCallback(()=>setNotice(null),[])

  useEffect(()=>{if(activeSession&&activeSession.id!==selectedSessionId)setSelectedSession(activeSession.id)},[activeSession,selectedSessionId,setSelectedSession])
  useEffect(()=>{
    const rows=accounts.data||[]
    const selected=rows.find((item)=>item.id===selectedAccountId)||rows.find((item)=>item.available)||null
    if(selected&&selected.id!==selectedAccountId){setSelectedAccount(selected.id);setSelectedPortfolio(selected.default_portfolio_id,selected.id)}
  },[accounts.data,selectedAccountId,setSelectedAccount,setSelectedPortfolio])

  const refresh=async()=>{await Promise.all([
    queryClient.invalidateQueries({queryKey:['broker-sessions']}),
    queryClient.invalidateQueries({queryKey:['broker-session-accounts']}),
    queryClient.invalidateQueries({queryKey:['accounts']}),
    queryClient.invalidateQueries({queryKey:['portfolios']}),
    queryClient.invalidateQueries({queryKey:['finflock-account']}),
  ])}

  // The Backend's Zerodha callback redirects here with ?zerodha_login=ok|error&session=<uuid>.
  const loginResult=searchParams.get('zerodha_login')
  const loginSessionId=searchParams.get('session')
  useEffect(()=>{
    if(!loginResult)return
    setNotice(loginResult==='ok'
      ?{severity:'success',message:'Zerodha login complete. The session connects within a few seconds.'}
      :{severity:'error',message:'Zerodha login failed. Try “Login with Zerodha” again.'})
    if(loginSessionId)setSelectedSession(loginSessionId)
    void refresh()
    const next=new URLSearchParams(searchParams)
    next.delete('zerodha_login');next.delete('session')
    setSearchParams(next,{replace:true})
  // eslint-disable-next-line react-hooks/exhaustive-deps
  },[loginResult,loginSessionId])
  useEffect(()=>{
    if(zerodhaLogin.isError)setNotice({severity:'error',message:zerodhaLogin.error instanceof Error?zerodhaLogin.error.message:'Zerodha login could not start.'})
  },[zerodhaLogin.isError,zerodhaLogin.error])

  const create=useMutation({
    mutationFn:(payload:StartPayload)=>request<BrokerGatewaySession>('broker-sessions/',mutationOptions('POST',payload)),
    onSuccess:async(session)=>{setUsername('');setPassword('');setSelectedSession(session.id);await refresh()},
  })
  const reconnect=useMutation({
    mutationFn:(sessionId:string)=>request<unknown>(`broker-sessions/${sessionId}/reconnect/`,mutationOptions('POST',{})),
    onSuccess:refresh,
  })
  const replaceCredentials=useMutation({
    mutationFn:({sessionId,username,password,marketDataSubscription}:{sessionId:string;username:string;password:string;marketDataSubscription:boolean})=>request<BrokerGatewaySession>(
      `broker-sessions/${sessionId}/credentials/`,mutationOptions('POST',{username,password,market_data_subscription:marketDataSubscription})),
    onSuccess:async()=>{setCredentialsFor(null);setReplacementUsername('');setReplacementPassword('');await refresh()},
  })
  const remove=useMutation({
    mutationFn:(sessionId:string)=>request<unknown>(`broker-sessions/${sessionId}/`,mutationOptions('DELETE')),
    onSuccess:async()=>{setDeleteTarget(null);if(deleteTarget?.id===selectedSessionId)setSelectedSession(null);await refresh()},
  })
  const selectedAccount=useMemo(()=>(accounts.data||[]).find((item)=>item.id===selectedAccountId)||(accounts.data||[])[0]||null,[accounts.data,selectedAccountId])

  const submit=(event:React.FormEvent)=>{
    event.preventDefault()
    if(!managedGatewayAvailable||marketDataSubscription===null)return
    create.mutate({display_name:displayName.trim()||`${mode==='live'?'Live':'Paper'} IBKR`,broker:'IBKR',username,password,mode,market_data_subscription:marketDataSubscription})
  }
  const chooseMode=(next:BrokerSessionMode)=>{setMode(next);if(next==='live'&&marketDataSubscription===false)setMarketDataSubscription(null)}
  const selectAccount=(account:BrokerSessionAccount)=>{setSelectedAccount(account.id);setSelectedPortfolio(account.default_portfolio_id,account.id)}
  const deleteBroker=deleteTarget?brokerLabel(sessionBroker(deleteTarget)):'broker'

  return <div className="page-stack broker-sessions-page">
    <PageHeader eyebrow="Broker connectivity" title="Broker Sessions" description="Provision and operate isolated paper and live broker sessions: Zerodha through FinFlock Broker, or IBKR through IB Gateway. Credentials are encrypted, consumed once, and never returned." />
    <section className="terminal-panel session-start-panel">
      <header className="panel-header"><div><h2>Start a broker session</h2><p>Each session gets its own child container, service token, accounts, and event cursor.</p></div><Plus /></header>
      <label className="account-picker">Broker<select aria-label="Broker" value={broker} onChange={(event)=>{setBroker(event.target.value as BrokerKind);create.reset()}}><option value="ZERODHA">Zerodha (FinFlock Broker)</option><option value="IBKR">IBKR (IB Gateway)</option></select></label>
      {broker==='ZERODHA'?<ZerodhaSessionForm pending={create.isPending} allowLiveTrading={system.data?.allow_live_trading===true} onSubmit={(payload)=>create.mutate(payload)} />:<>
        {brokerDeployment&&!managedGatewayAvailable&&<p className="inline-warning" role="status">Managed IB Gateway session creation is unavailable.
          {brokerDeployment.missing.length>0&&<> Missing configuration: <code>{brokerDeployment.missing.join(', ')}</code>.</>}
          {brokerDeployment.invalid.length>0&&<> Invalid configuration: <code>{brokerDeployment.invalid.join(', ')}</code>.</>}
        </p>}
        {system.isError&&<p className="inline-warning" role="status">Managed IB Gateway availability could not be determined. Session creation is disabled.</p>}
        <form className="form-grid session-start-form" onSubmit={submit}>
          <label>Display name<input aria-label="Display name" value={displayName} maxLength={128} onChange={(event)=>setDisplayName(event.target.value)} placeholder="Primary live" /></label>
          <label>IBKR username<input aria-label="IBKR username" value={username} maxLength={128} required autoComplete="username" onChange={(event)=>setUsername(event.target.value)} /></label>
          <label>Password<input aria-label="IBKR password" type="password" value={password} maxLength={512} required autoComplete="new-password" onChange={(event)=>setPassword(event.target.value)} /></label>
          <fieldset className="mode-control"><legend>Trading mode</legend><label><input type="radio" name="ibkr-mode" value="paper" checked={mode==='paper'} onChange={()=>chooseMode('paper')} />Paper</label><label><input type="radio" name="ibkr-mode" value="live" checked={mode==='live'} onChange={()=>chooseMode('live')} />Live</label></fieldset>
          <MarketDataSubscriptionField name="ibkr-market-data" mode={mode} value={marketDataSubscription} onChange={setMarketDataSubscription} />
          <button className="button-primary form-submit" type="submit" disabled={create.isPending||!managedGatewayAvailable||marketDataSubscription===null}>{create.isPending?'Starting…':'Start session'}</button>
        </form>
      </>}
      {create.isError&&<ErrorState title="Session was not started" error={create.error} compact />}
    </section>

    {sessions.isError?<ErrorState title="Broker sessions are unavailable" error={sessions.error} onRetry={()=>void sessions.refetch()} />:
      !(sessions.data||[]).length?<EmptyState title="No broker sessions" description="Start a paper or live session above. Multiple sessions can run concurrently." />:
      <section className="session-card-grid" aria-label="Broker session list">{(sessions.data||[]).map((session)=>{
        const kind=sessionBroker(session)
        return <article key={session.id} className={`session-card ${session.id===activeSession?.id?'selected':''}`}>
        <header><div><h2>{session.display_name}</h2><p>{kind==='ZERODHA'?(session.zerodha_user_id?`Kite ${session.zerodha_user_id}`:'Kite user pending login'):session.username_hint}</p></div><div className="badge-row"><StatusBadge status={brokerLabel(kind)} tone="info"/><StatusBadge status={session.mode}/><StatusBadge status={session.status}/></div></header>
        {kind==='ZERODHA'?<dl className="detail-list"><div><dt>Kite user</dt><dd>{session.zerodha_user_id||'—'}</dd></div><div><dt>Kite token</dt><dd>{zerodhaTokenExpiryLabel(session.zerodha_token_expires_at)}</dd></div>{session.mode==='paper'&&<div><dt>Starting capital</dt><dd>{formatInr(session.initial_capital)}</dd></div>}<div><dt>Container</dt><dd>{session.container_status||'Pending'}</dd></div><div><dt>Accounts</dt><dd>{session.account_count}</dd></div><div><dt>Last check</dt><dd>{formatDateTime(session.last_checked_at)}</dd></div></dl>
          :<dl className="detail-list"><div><dt>Container</dt><dd>{session.container_status||'Pending'}</dd></div><div><dt>Market data</dt><dd>{session.market_data_type==='LIVE'?'Real-time':'Delayed'}</dd></div><div><dt>Accounts</dt><dd>{session.account_count}</dd></div><div><dt>Last check</dt><dd>{formatDateTime(session.last_checked_at)}</dd></div></dl>}
        {kind==='IBKR'&&session.mode==='live'&&!session.connected&&<p className="inline-warning session-2fa">Open noVNC and complete IBKR 2FA.</p>}
        {showZerodhaLogin(session)&&<p className="inline-warning">Not connected: log in with Zerodha (password and TOTP) to reconnect this session. Its strategies stay bound; no need to delete it. The login lasts until about 06:00 IST.</p>}
        {session.last_error&&<p className="session-error"><strong>Last error</strong>{session.last_error}</p>}
        {kind==='IBKR'&&credentialsFor===session.id?<form className="replacement-credentials" onSubmit={(event)=>{event.preventDefault();if(replacementSubscription!==null)replaceCredentials.mutate({sessionId:session.id,username:replacementUsername,password:replacementPassword,marketDataSubscription:replacementSubscription})}}>
          <label>IBKR username<input aria-label={`Replacement username for ${session.display_name}`} value={replacementUsername} required onChange={(event)=>setReplacementUsername(event.target.value)} /></label>
          <label>Password<input aria-label={`Replacement password for ${session.display_name}`} type="password" value={replacementPassword} required autoComplete="new-password" onChange={(event)=>setReplacementPassword(event.target.value)} /></label>
          <MarketDataSubscriptionField name={`market-data-${session.id}`} mode={session.mode} value={replacementSubscription} onChange={setReplacementSubscription} />
          <div><button className="button-primary" disabled={replaceCredentials.isPending||replacementSubscription===null}>Submit credentials</button><button className="button-quiet" type="button" onClick={()=>setCredentialsFor(null)}>Cancel</button></div>
        </form>:null}
        <footer className="session-actions">
          <button className="button-secondary" onClick={()=>setSelectedSession(session.id)} disabled={session.id===activeSession?.id}>Select</button>
          {kind==='ZERODHA'
            ?(showZerodhaLogin(session)&&<button className="button-primary" disabled={zerodhaLogin.isPending} onClick={()=>zerodhaLogin.mutate(session.id)}><LogIn />{zerodhaLogin.isPending&&zerodhaLogin.variables===session.id?'Opening Zerodha…':'Login with Zerodha'}</button>)
            :(session.novnc_url?<a className="button-primary" href={session.novnc_url} target="_blank" rel="noreferrer">Open noVNC<ExternalLink /></a>:null)}
          <button className="button-secondary" disabled={reconnect.isPending||!session.commands_enabled} onClick={()=>reconnect.mutate(session.id)}><RefreshCw />Reconnect</button>
          {kind==='IBKR'&&<button className="button-secondary" onClick={()=>{setCredentialsFor(session.id);setReplacementUsername('');setReplacementPassword('');setReplacementSubscription(session.market_data_type==='LIVE')}}><KeyRound />Re-enter credentials</button>}
          <button className="button-danger-subtle" onClick={()=>setDeleteTarget(session)}><Trash2 />Delete</button>
        </footer>
      </article>})}</section>}

    {activeSession&&<section className="terminal-panel session-account-panel"><header className="panel-header"><div><h2>Selected session and account</h2><p>{activeSession.display_name} · {brokerLabel(sessionBroker(activeSession))} · explicit portfolio routing</p></div><StatusBadge status={activeSession.status}/></header>
      {accounts.isError?<ErrorState error={accounts.error} compact />:!(accounts.data||[]).length?<p className="inline-note">{sessionBroker(activeSession)==='ZERODHA'?'No accounts have been discovered yet. Log in with Zerodha, then wait for the next session check.':'No accounts have been discovered yet. Complete gateway login and 2FA, then wait for the next session check.'}</p>:<>
        <label className="account-picker">Account<select aria-label="Session account" value={selectedAccount?.id||''} onChange={(event)=>{const account=(accounts.data||[]).find((item)=>item.id===Number(event.target.value));if(account)selectAccount(account)}}>{(accounts.data||[]).map((account)=><option key={account.id} value={account.id}>{account.alias||account.account_id}</option>)}</select></label>
        {selectedAccount&&<dl className="metric-grid compact account-summary"><div className="metric-card"><dt>Net liquidation</dt><dd>{formatMoney(selectedAccount.net_liquidation,selectedAccount.base_currency)}</dd></div><div className="metric-card"><dt>Available cash</dt><dd>{formatMoney(selectedAccount.available_cash,selectedAccount.base_currency)}</dd></div><div className="metric-card"><dt>Buying power</dt><dd>{formatMoney(selectedAccount.buying_power,selectedAccount.base_currency)}</dd></div><div className="metric-card"><dt>Daily P&amp;L</dt><dd>{formatMoney(selectedAccount.daily_pnl,selectedAccount.base_currency)}</dd></div><div className="metric-card"><dt>Portfolio route</dt><dd>{selectedAccount.default_portfolio_id||'Pending'}</dd></div></dl>}
      </>}
    </section>}
    {(reconnect.isError||replaceCredentials.isError||remove.isError)&&<ErrorState title="Session action failed" error={reconnect.error||replaceCredentials.error||remove.error} compact />}
    <ConfirmActionDialog open={Boolean(deleteTarget)} title={`Delete ${deleteTarget?.display_name||'broker session'}?`} description={`The child container and monitoring will stop, bound strategies will pause, and existing ${deleteBroker} orders are not automatically cancelled.`} confirmLabel="Delete session" requireReason={false} pending={remove.isPending} onClose={()=>setDeleteTarget(null)} onConfirm={()=>{if(deleteTarget)remove.mutate(deleteTarget.id)}} />
    {notice&&<Snackbar severity={notice.severity} message={notice.message} onClose={dismissNotice} />}
  </div>
}
