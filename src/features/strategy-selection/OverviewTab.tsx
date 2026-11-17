import type {BoardPayload, ChainSourceInfo, Check, InstanceRecord} from './types'
import {CheckLine, CheckList, ModeBadge, StateBadge, Tile, dash, inr, num, pct, show} from './shared'

const NODE_TITLES: Record<string, string> = {
  Q1_shock_event: 'Q1 · Shock or event?', Q2_premium: 'Q2 · Premium worth selling?', Q3_direction: 'Q3 · Direction',
}

function NodeCard({name, checks}: {name: string; checks: Check[]}) {
  const failed = checks.some((c) => c.status === 'FAIL')
  const unknown = checks.some((c) => c.status === 'UNAVAILABLE')
  const icon = name === 'Q3_direction' ? 'i' : failed ? '✕' : unknown ? '?' : name === 'Q2_premium' ? '–' : '✓'
  return <div className="ss-node">
    <strong>{icon} {NODE_TITLES[name]}</strong>
    {checks.map((c) => <div key={c.rule_id} className="ss-muted">{c.label}: <b>{show(c.observed)}</b> {c.comparator} {show(c.threshold)}{c.detail ? ` · ${c.detail}` : ''}</div>)}
  </div>
}

export function RegimePanel({board}: {board: BoardPayload}) {
  const {regime} = board
  const s = regime.supporting
  const all = ['IRON_CONDOR', 'PUT_CREDIT_SPREAD', 'CALL_CREDIT_SPREAD', 'IRON_BUTTERFLY']
  return <section className="panel ss-section">
    <h3>A · Market regime</h3>
    <div className="ss-regime-head">
      <span className={`ss-regime-badge ss-badge-${regime.regime}`} style={{color: `var(--${{RANGE: 'accent', UP_TREND: 'positive', DOWN_TREND: 'critical', EXPANSION: 'warning', LOW_PREMIUM: 'warning'}[regime.regime] || 'neutral'})`}}>{regime.regime.replace('_', ' ')}</span>
      <ul className="ss-reasons">{regime.reason.map((r) => <li key={r}>{r}</li>)}</ul>
    </div>
    <div className="ss-nodes">{Object.entries(regime.nodes).map(([name, checks]) => <NodeCard key={name} name={name} checks={checks} />)}</div>
    <div className="ss-tiles">
      <Tile label="Spot" value={num(s.spot)} helper={s.spot_ts ? `as of ${String(s.spot_ts).slice(11, 19)}` : undefined} />
      <Tile label="Prev close" value={num(s.previous_close)} helper={s.previous_close_date || undefined} />
      <Tile label="ATR(14)" value={num(s.atr, 1)} helper={s.atr_asof ? `as of ${s.atr_asof}` : 'unavailable'} />
      <Tile label="Today (ATR)" value={num(s.move_today_atr, 3)} />
      <Tile label="Band" value={s.band ? `${num(s.band.low, 0)}–${num(s.band.high, 0)}` : dash} helper={s.band ? `anchor ${s.band.anchor_date}` : undefined} />
      <Tile label="Spot vs band" value={s.spot_vs_band || dash} />
      <Tile label="IV score · RPS" value={`${num(s.iv_score, 1)} · ${num(s.rps, 1)}`} />
      <Tile label="2-session (ATR)" value={num(s.move_two_session_atr, 3)} helper={`3-session ${num(s.move_three_session_atr, 3)}`} />
      <Tile label="Prev session (ATR)" value={num(s.move_prev_session_atr, 3)} />
      <Tile label="Session O/H/L" value={`${num(s.session_open, 0)} / ${num(s.session_high, 0)} / ${num(s.session_low, 0)}`} />
      <Tile label="ATM IV · hv20" value={`${pct(s.front_atm_iv)} · ${pct(s.realised_vol)}`} helper={`IV/RV ${num(s.iv_rv_ratio, 3)}`} />
      <Tile label="Events today" value={s.events_today === null ? 'unavailable' : (s.events_today?.length ? s.events_today.join(', ') : 'none')} />
    </div>
    <div><h3>Permitted structures <ModeBadge mode={regime.whitelist_mode} /></h3>
      <div className="ss-row">{all.map((st) => <span key={st} className={`ss-badge ${regime.permitted_structures.includes(st) ? 'ss-selected' : 'ss-rejected'}`}><span aria-hidden="true" />{st.replaceAll('_', ' ')}</span>)}</div>
    </div>
    <div><h3>Decision time</h3><CheckLine check={regime.decision_time} /></div>
  </section>
}

export function FreshnessPanel({board}: {board: BoardPayload}) {
  const upcoming = board.regime.supporting.upcoming_events as {date: string; name: string; impact: string}[] | null
  return <section className="panel ss-section">
    <h3>Data freshness &amp; anchors</h3>
    <p className="ss-muted">Missing or stale inputs never count as a pass.</p>
    <ChainSourceNote source={board.market.chain_source as ChainSourceInfo | undefined} />
    <CheckList checks={board.freshness} />
    <h3>Upcoming events</h3>
    {upcoming === null ? <p className="ss-muted">Event calendar unavailable (enable the intelligence context calendar).</p>
      : upcoming.length ? upcoming.map((e) => <div key={`${e.date}-${e.name}`} className="ss-row ss-muted"><span>{e.name}</span><span style={{marginLeft: 'auto'}}>{e.date} · {e.impact || 'n/a'}</span></div>)
        : <p className="ss-muted">No scheduled events in the next 30 days.</p>}
    {board.market.errors?.length ? <div className="ss-note ss-note-warning">{board.market.errors.map((e: string) => <div key={e}>{e}</div>)}</div> : null}
  </section>
}

function istTime(value: string): string {
  const when = new Date(value)
  return Number.isNaN(when.getTime()) ? value
    : when.toLocaleString('en-IN', {timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false})
}

function ChainSourceNote({source}: {source?: ChainSourceInfo}) {
  if (!source) return null
  if (source.source === 'IBKR') return <p className="ss-muted">Option chain: the board's own IBKR snapshot.</p>
  return <div className="ss-box">
    <div><b>Option chain: reused from the strategies</b> (the board never asks IBKR itself; chains older than {Math.round((source.max_age_s ?? 900) / 60)} min are not used).</div>
    {source.captures.length
      ? source.captures.map((c) => <div key={c.expiry} className="ss-muted">Expiry {c.expiry}: {c.strikes} strikes, captured {Math.round(c.age_s)} s ago{c.source_instance_id ? ` by instance ${c.source_instance_id}` : ''}</div>)
      : <div className="ss-muted">No recent strategy chain: the board evaluates when a strategy is scanning for an entry.</div>}
  </div>
}

function EngineDecision({i}: {i: InstanceRecord}) {
  const d = i.engine_decision || {}
  const selector = i.engine_path === 'TWO_SIDED_SELECTOR'
  return <div className="ss-box">
    <div><b>Engine's own latest decision</b> · {selector ? 'two-sided selector (picks its own expiry and strikes)' : 'ranked template legs'}</div>
    {d.status
      ? <div className="ss-muted">{d.status}{d.evaluated_at ? ` at ${istTime(d.evaluated_at)} IST` : ''}: {d.reason || dash}{d.entry_score !== undefined ? ` · RPS ${show(d.entry_score)} vs ${show(d.entry_threshold)}` : ''}</div>
      : <div className="ss-muted">No entry decision recorded yet.</div>}
    {selector && <div className="ss-muted">Board candidates for this instance show the engine's numbers on the board's legs, not a would-enter verdict: this engine path does not rank template legs.</div>}
  </div>
}

export function InstancePanel({board}: {board: BoardPayload}) {
  const uncovered = (board.market.uncovered_instances || []) as {id: number; name: string; definition__key: string}[]
  return <section className="panel ss-section">
    <h3>Instance state (position awareness)</h3>
    <p className="ss-muted">Only FLAT instances may select (plan Figure 6).</p>
    {board.instances.map((i) => <div key={i.instance_id} className="ss-box">
      <div className="ss-row"><strong>{i.name}</strong><span className="ss-muted">{i.profile} · {i.structures.map((s) => s.replaceAll('_', ' ').toLowerCase()).join(', ')}</span>
        <span style={{marginLeft: 'auto'}} className="ss-row"><StateBadge state={i.execution_mode} /><StateBadge state={i.state} /></span></div>
      <div className="ss-muted">Engine state {i.engine_state}{i.enabled ? '' : ' (disabled)'} · lots {i.lots} · last evaluation {i.monitoring_age_s === null ? 'none' : `${Math.round(i.monitoring_age_s)} s ago`}</div>
      {i.pending_order_ref && <div className="ss-muted">Pending {i.pending_order_ref}</div>}
      {i.open_positions.map((p) => <div key={String(p.expiry)} className="ss-muted">Open: {p.structure} {p.expiry} shorts {show(p.short_strikes)}</div>)}
      <EngineDecision i={i} />
      <div className="ss-muted">Engine gates: RPS {num(i.engine_gate.rps as number, 1)} vs {show(i.engine_gate.rps_threshold)} · IV score ≥ {show(i.engine_gate.iv_score_threshold)} · TQS {show(i.engine_gate.tqs_threshold)} (graded, not enforced by the engine) · min net P&amp;L {show(i.engine_gate.min_net_pnl)} · cost/leg/lot ₹{show(i.engine_gate.round_trip_cost_per_lot)}</div>
    </div>)}
    {uncovered.length > 0 && <div className="ss-note">Not covered by the plan (not evaluated): {uncovered.map((u) => `${u.name} (${u.definition__key})`).join(', ')}</div>}
    <div className="ss-note">Each instance is ranked separately; instances are never compared for rank.</div>
  </section>
}

export function EligibilityCards({board}: {board: BoardPayload}) {
  return <div className="ss-grid-cards">{board.structures.map((s) => <article key={s.key} className={`ss-card state-${s.display_state}`}>
    <header><div><strong>{s.structure.replaceAll('_', ' ')}</strong><small>{s.instance_name} · {s.profile} · instance {s.instance_state}</small></div><StateBadge state={s.display_state} /></header>
    <div className="ss-box">{s.blocking.length ? `Blocked: ${s.blocking.join('; ')}` : s.awaiting.length ? `Awaiting: ${s.awaiting.join('; ')}` : 'Structure-level checks pass. Candidate checks decide eligibility.'}</div>
    {s.shadow_flags.length > 0 && <div className="ss-box ss-box-shadow">Shadow flags (would block when enforced): {s.shadow_flags.join('; ')}</div>}
    <div className="ss-row">{(['SELECTED', 'ELIGIBLE', 'AWAITING', 'REJECTED'] as const).map((k) => <span key={k} className={`ss-badge ${{SELECTED: 'ss-selected', ELIGIBLE: 'ss-eligible', AWAITING: 'ss-awaiting', REJECTED: 'ss-rejected'}[k]}`}>{s.counts?.[k] ?? 0} {k.toLowerCase()}</span>)}</div>
    <details className="ss-details"><summary>{s.checks.length} structure-level checks</summary><CheckList checks={s.checks} /></details>
  </article>)}</div>
}

export function TopCandidates({board, onOpen}: {board: BoardPayload; onOpen: (id: string) => void}) {
  return <div className="ss-grid-cards">{board.top_candidates.map((t) => {
    const c = board.candidates.find((x) => x.candidate_id === t.candidate_id)
    return <article key={t.instance_id} className={`ss-card state-${c ? c.display_state : 'REJECTED'}`}>
      <header><div><small>{t.instance_name}</small><strong>{c ? `${c.structure.replaceAll('_', ' ')} · ${c.expiry} · ${c.legs.filter((l) => l.side === 'SELL').map((l) => `${l.strike}${l.right}`).join(' / ')}` : 'No eligible candidate'}</strong></div>
        {c && <StateBadge state={c.display_state} rank={c.rank} />}</header>
      {c && <div className="ss-tiles">
        <Tile label="Credit (exec)" value={inr(c.metrics.credit_inr)} />
        <Tile label="Max loss" value={inr(c.metrics.max_loss_inr)} />
        <Tile label="Net EV" value={inr(c.metrics.net_ev_inr)} />
        <Tile label="POP" value={pct(c.metrics.pop)} />
      </div>}
      <div className="ss-box">{t.reason}</div>
      {c && <button className="button-secondary" onClick={() => onOpen(c.candidate_id)}>Open decision record</button>}
    </article>
  })}</div>
}

export function OverviewTab({board, onOpen}: {board: BoardPayload; onOpen: (id: string) => void}) {
  return <div className="ss-page">
    <div className="ss-grid-3"><RegimePanel board={board} /><FreshnessPanel board={board} /><InstancePanel board={board} /></div>
    <section className="panel ss-section"><h3>B · Strategy eligibility</h3><EligibilityCards board={board} /></section>
    <section className="panel ss-section"><h3>Top candidate per instance</h3><TopCandidates board={board} onOpen={onOpen} /></section>
  </div>
}
