/* FinFlock Strategy Selection board. Renders the engine's JSON API; contains no data of its own. */
"use strict";
const S = {tab: "overview", status: null, regime: null, strategies: null, opps: null, exec: null, port: null,
           selStrategy: null, family: "", oppFilter: {stage: "", family: "", q: ""}, compare: [], decFilter: ""};
const $ = (s, el = document) => el.querySelector(s);
const esc = (x) => String(x ?? "").replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const inr = (x, d = 0) => x == null ? "—" : (x < 0 ? "−₹" : "₹") + Math.abs(x).toLocaleString("en-IN", {maximumFractionDigits: d, minimumFractionDigits: d});
const pct = (x, d = 1) => x == null ? "—" : (100 * x).toFixed(d) + "%";
const num = (x, d = 2) => x == null ? "—" : Number(x).toLocaleString("en-IN", {maximumFractionDigits: d, minimumFractionDigits: d});
const fmt = (v) => v == null ? "—" : Array.isArray(v) ? (v.length ? v.join(", ") : "none") : typeof v === "number" ? String(+v.toFixed(4)) : typeof v === "object" ? JSON.stringify(v) : String(v);
const tm = (iso) => iso ? new Date(iso).toLocaleString("en-GB", {day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit"}) : "—";
const REG_LABEL = (r) => (r || "—").replace(/_/g, " ");
const STAGE_CHIP = {EXECUTION_ELIGIBLE: "c-green", APPROVED_FOR_REVIEW: "c-blue", VALIDATED: "c-violet", REJECTED: "c-red", AWAITING_DATA: "c-amber", NO_SIGNAL: "c-grey", UNSUITABLE: "c-grey"};
const STAGE_TXT = {EXECUTION_ELIGIBLE: "Execution eligible", APPROVED_FOR_REVIEW: "Approved for review", VALIDATED: "Validated (risk blocked)", REJECTED: "Rejected", AWAITING_DATA: "Awaiting data", NO_SIGNAL: "No signal", UNSUITABLE: "Unsuitable"};
const FIT_CHIP = {SUITABLE: "c-green", CONDITIONAL: "c-amber", UNSUITABLE: "c-grey"};
const chip = (cls, t) => `<span class="chip ${cls}"><i></i>${esc(t)}</span>`;
const icon = (st) => `<span class="ic ${st}">${{PASS: "✓", FAIL: "✕", UNAVAILABLE: "?", NOT_CONFIGURED: "–", INFO: "i"}[st] || "·"}</span>`;
function toast(m) { const t = $("#toast"); t.textContent = m; t.style.display = "block"; clearTimeout(toast.t); toast.t = setTimeout(() => t.style.display = "none", 3500); }

async function get(p) { const r = await fetch(p); return r.json(); }
async function post(p, body) {
  const h = {"Content-Type": "application/json"};
  try { const tok = localStorage.getItem("ff_token"); if (tok) h["X-FinFlock-Token"] = tok; } catch (e) { /* storage unavailable */ }
  const r = await fetch(p, {method: "POST", headers: h, body: JSON.stringify(body || {})});
  return r.json();
}

/* ------------------------------------------------------------------ status / header */
async function loadStatus() {
  try { S.status = await get("/api/status"); } catch (e) { S.status = null; }
  const st = S.status;
  const ib = st && st.ibkr;
  $("#chip-ibkr").className = "chip " + (ib && ib.connected ? "c-green" : "c-red");
  $("#chip-ibkr").innerHTML = `<i></i>IBKR ${ib && ib.connected ? "CONNECTED · " + esc(ib.account || "") + (ib.paper_account ? " · PAPER" : "") : "DISCONNECTED"}`;
  const m = st ? st.execution_mode : "—";
  $("#chip-mode").className = "chip " + (m === "LIVE" ? "c-red" : m === "PAPER" ? "c-blue" : "c-grey");
  $("#chip-mode").innerHTML = `<i></i>EXECUTION ${esc(m)}`;
  $("#chip-kill").className = "chip " + (st && st.kill_switch ? "c-red" : "c-grey");
  $("#chip-kill").innerHTML = `<i></i>KILL SWITCH ${st && st.kill_switch ? "ON" : "OFF"}`;
  $("#chip-run").textContent = st && st.last_run ? "Evaluated " + tm(st.last_run.as_of) : "No evaluation yet";
  $("#sidefoot").innerHTML = st ? `<b style="color:#fff">Engine ${esc(st.engine_version)}</b><br>${st.strategies_registered} strategies · stage ${st.rollout_stage}<br>Scheduler ${st.scheduler.running ? "running" : "stopped"}` : "Engine not reachable";
  const al = [];
  if (!st) al.push(`<div class="banner red"><b>Engine not reachable.</b> Start it with <span class="mono">python3 finflock_strategy_engine.py serve</span>.</div>`);
  else {
    if (!ib.connected) al.push(`<div class="banner red"><b>IBKR is not connected.</b> No market, account or order data is available, so nothing is evaluated or traded. ${esc(ib.last_error || "")}</div>`);
    if (st.execution_mode_problems && st.execution_mode_problems.length) al.push(`<div class="banner amber"><b>Requested execution mode ${esc(st.requested_mode)} is not active:</b> ${esc(st.execution_mode_problems.join("; "))}</div>`);
    if (st.scheduler.last_error) al.push(`<div class="banner amber"><b>Scheduler error:</b> ${esc(st.scheduler.last_error)}</div>`);
  }
  $("#alerts").innerHTML = al.join("");
  try { const o = await get("/api/opportunities"); $("#n-opps").textContent = o.opportunities.length; } catch (e) { /* count stays */ }
}

/* ------------------------------------------------------------------ routing */
async function render() {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("on", t.dataset.tab === S.tab));
  const v = $("#view");
  try {
    if (S.tab === "overview") { [S.regime, S.strategies, S.opps] = await Promise.all([get("/api/regime"), get("/api/strategies"), get("/api/opportunities")]); renderOverview(v); }
    if (S.tab === "library") { S.strategies = await get("/api/strategies"); renderLibrary(v); }
    if (S.tab === "regime") { S.regime = await get("/api/regime"); renderRegime(v); }
    if (S.tab === "opps") { S.opps = await get("/api/opportunities"); renderOpps(v); }
    if (S.tab === "compare") { S.opps = S.opps || await get("/api/opportunities"); renderCompare(v); }
    if (S.tab === "exec") { S.exec = await get("/api/execution"); renderExec(v); }
    if (S.tab === "portfolio") { S.port = await get("/api/portfolio"); renderPortfolio(v); }
  } catch (e) { v.innerHTML = `<div class="banner red">Could not load data: ${esc(e)}</div>`; }
  if (S.opps) $("#n-opps").textContent = S.opps.opportunities.length;
  $("#n-cmp").textContent = S.compare.length;
}

function chkRow(c) {
  return `<div class="chk">${icon(c.status)}<div>${esc(c.label)}<span class="mode ${c.mode}">${c.mode}</span>${c.detail ? `<div class="muted small">${esc(c.detail)}</div>` : ""}</div>
    <div class="v">${esc(fmt(c.observed))} <span class="muted">${esc(c.comparator)}</span> ${esc(fmt(c.threshold))}</div></div>`;
}

/* ------------------------------------------------------------------ A · Market Overview */
function renderOverview(v) {
  const cur = S.regime && S.regime.current;
  if (!cur) { v.innerHTML = `<div class="card"><div class="empty">No regime assessment yet.<br>The engine evaluates every 5 minutes once IBKR is connected; use <b>Evaluate now</b> to run one immediately.</div></div>`; return; }
  const inputs = Object.values(cur.data_freshness || {});
  const strat = (S.strategies && S.strategies.strategies) || [];
  const relevant = strat.filter((s) => s.last && s.last.regime_fit && s.last.regime_fit.fit !== "UNSUITABLE");
  const byStage = {};
  (S.opps.opportunities || []).forEach((o) => byStage[o.stage] = (byStage[o.stage] || 0) + 1);
  const pend = cur.pending_regime ? `<div class="banner blue" style="margin:8px 0">Pending change to <b>${REG_LABEL(cur.pending_regime)}</b>: needs ${cur.confirmation_needed} consecutive observations before it is confirmed.</div>` : "";
  v.innerHTML = `
  <div class="card hero">
    <div>
      <div class="lbl">Market regime · NIFTY · ${tm(cur.as_of)}</div>
      <div class="regime">${REG_LABEL(cur.confirmed)}</div>
      <div class="row">${chip("c-blue", "Confidence " + pct(cur.confidence, 0))} ${chip("c-grey", "Volatility " + (cur.vol_state || "—"))} ${cur.observed !== cur.confirmed ? chip("c-amber", "Observed " + REG_LABEL(cur.observed)) : ""} ${cur.transition ? chip("c-violet", "Transition") : ""}</div>
      <div class="conf"><div style="width:${Math.round(100 * (cur.confidence || 0))}%"></div></div>
      ${pend}
      <div class="lbl" style="margin-top:10px">Evidence</div><ul class="ev">${(cur.evidence || []).map((e) => `<li>${esc(e)}</li>`).join("")}</ul>
      ${(cur.conflicts || []).length ? `<div class="lbl" style="margin-top:8px">Conflicting signals</div><ul class="ev">${cur.conflicts.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}
    </div>
    <div>
      <div class="lbl">Data connection & freshness</div>
      ${inputs.map((i) => `<div class="inp"><span class="dot ${i.available ? "ok" : "no"}"></span><div>${esc(i.name)}<div class="muted small">${esc(i.note || i.source || "")}</div></div><div class="v">${esc(i.as_of ? tm(i.as_of) : i.available ? "" : "unavailable")}</div></div>`).join("")}
    </div>
  </div>
  <div class="grid g21" style="margin-top:14px">
    <div class="card"><h3>Strategies relevant to ${REG_LABEL(cur.confirmed)}</h3><div class="sub">Regime fit is the first filter; each strategy's own signal, data, risk and capital checks still decide.</div>
      ${relevant.length ? `<div class="slist">${relevant.map((s) => `<div class="scard" data-sid="${s.id}"><div class="row"><b>${esc(s.name)}</b><span style="margin-left:auto">${chip(FIT_CHIP[s.last.regime_fit.fit], s.last.regime_fit.fit)}</span></div><p>${esc(s.last.explanation || "")}</p></div>`).join("")}</div>` : `<div class="empty">No strategy is suited to this regime. "No trade" is a valid outcome.</div>`}
    </div>
    <div class="card"><h3>Opportunity landscape</h3><div class="sub">From the latest evaluation</div>
      ${["EXECUTION_ELIGIBLE", "APPROVED_FOR_REVIEW", "VALIDATED", "AWAITING_DATA", "REJECTED"].map((k) => `<div class="inp"><span></span><div>${chip(STAGE_CHIP[k], STAGE_TXT[k])}</div><div class="v">${byStage[k] || 0}</div></div>`).join("")}
      <div class="lbl" style="margin-top:12px">Entry gates</div>
      ${(S.opps.entry_gates || []).length ? S.opps.entry_gates.map((g) => `<div class="inp"><span class="dot no"></span><div>${esc(g)}</div><div></div></div>`).join("") : `<div class="inp"><span class="dot ok"></span><div>All entry gates open</div><div></div></div>`}
    </div>
  </div>`;
  v.querySelectorAll(".scard").forEach((c) => c.onclick = () => { S.selStrategy = c.dataset.sid; S.tab = "library"; render(); });
}

/* ------------------------------------------------------------------ B · Strategy Library */
function renderLibrary(v) {
  const data = S.strategies;
  const fams = data.families;
  const list = data.strategies.filter((s) => !S.family || s.family === S.family);
  const sel = data.strategies.find((s) => s.id === S.selStrategy) || list[0];
  S.selStrategy = sel && sel.id;
  const groups = {};
  list.forEach((s) => (groups[s.family] = groups[s.family] || []).push(s));
  v.innerHTML = `
  <div class="filters"><select class="sel" id="fam"><option value="">All five families</option>${Object.entries(fams).map(([k, t]) => `<option value="${k}" ${S.family === k ? "selected" : ""}>${t}</option>`).join("")}</select>
    <span class="muted">Click a strategy for its logic, parameters, requirements and risk.</span></div>
  <div class="grid g2" style="grid-template-columns:1fr 1.25fr">
    <div>${Object.entries(groups).map(([f, ss]) => `<div class="fam"><h4>${fams[f]}</h4><div class="slist" style="grid-template-columns:1fr">${ss.map((s) => `
      <div class="scard ${s.id === S.selStrategy ? "sel" : ""}" data-sid="${s.id}"><div class="row"><b>${esc(s.name)}</b><span style="margin-left:auto">${s.last && s.last.regime_fit ? chip(FIT_CHIP[s.last.regime_fit.fit], s.last.regime_fit.fit) : chip("c-grey", "not evaluated")}</span></div>
      <p>${esc(s.instrument)} · ${s.defined_risk ? "defined risk" : "open risk"} · mode <b>${esc(s.mode)}</b>${s.best_stage ? " · best: " + STAGE_TXT[s.best_stage] : ""}</p></div>`).join("")}</div></div>`).join("")}</div>
    <div>${sel ? strategyDetail(sel) : ""}</div>
  </div>`;
  $("#fam").onchange = (e) => { S.family = e.target.value; renderLibrary(v); };
  v.querySelectorAll(".scard").forEach((c) => c.onclick = () => { S.selStrategy = c.dataset.sid; renderLibrary(v); });
  v.querySelectorAll("[data-mode]").forEach((b) => b.onclick = async () => {
    const r = await post("/api/control/strategy", {id: sel.id, mode: b.dataset.mode});
    toast(r.ok ? `${sel.name}: ${r.mode}` : r.error); S.strategies = await get("/api/strategies"); renderLibrary(v);
  });
}

function strategyDetail(s) {
  const reg = (arr, cls) => arr.map((r) => chip(cls, REG_LABEL(r))).join(" ");
  return `<div class="card"><div class="lbl">${esc(S.strategies.families[s.family])} · ${esc(s.instrument)}</div><h3 style="font-size:17px;margin-top:4px">${esc(s.name)}</h3>
    <div class="row" style="margin:8px 0">${["OFF", "SHADOW", "AUTO"].map((m) => `<button class="btn sm ${s.mode === m ? "" : "ghost"}" data-mode="${m}">${m}</button>`).join("")}<span class="muted small">AUTO = executes when every condition passes and execution is enabled</span></div>
    <p style="line-height:1.55">${esc(s.logic)}</p>
    <div class="lbl">Suitable regimes</div><div style="margin:4px 0 8px">${reg(s.suitable, "c-green")} ${reg(s.conditional, "c-amber")}</div>
    <div class="grid g2"><div><div class="lbl">Supports entry</div><p class="small">${esc(s.supports)}</p></div><div><div class="lbl">Invalidates</div><p class="small">${esc(s.invalidates)}</p></div></div>
    <div class="lbl">Risk</div><p class="small">${esc(s.risk)}</p>
    <div class="lbl">Data required</div><p class="small mono">${esc(s.data.join(", "))}</p>
    ${s.last && s.last.missing_inputs && s.last.missing_inputs.length ? `<div class="banner amber">Unavailable inputs: ${esc(s.last.missing_inputs.join("; "))}</div>` : ""}
    <details ${s.parameters.length ? "open" : ""}><summary>${s.parameters.length} strategy-specific parameters</summary>
      <div class="tbl"><table><thead><tr><th>Parameter</th><th>Value</th><th>Status</th><th>Logic</th></tr></thead><tbody>
      ${s.parameters.map((p) => `<tr><td class="mono">${esc(p.name)}</td><td class="mono">${esc(fmt(p.value))}</td><td>${esc(p.status)}</td><td class="small">${esc(p.source)}</td></tr>`).join("") || `<tr><td colspan="4" class="muted">Uses the board's shared registry (see Execution & Decisions → configuration)</td></tr>`}</tbody></table></div></details>
    <details><summary>Latest signal checks (${(s.signal_checks || []).length})</summary>${(s.signal_checks || []).map(chkRow).join("") || `<div class="muted small">No signal checks recorded</div>`}</details>
    <div class="lbl" style="margin-top:8px">Latest explanation</div><p class="small">${esc((s.last && s.last.explanation) || "Not evaluated yet")}</p></div>`;
}

/* ------------------------------------------------------------------ C · Regime Analysis */
function renderRegime(v) {
  const R = S.regime;
  if (!R.current) { v.innerHTML = `<div class="card"><div class="empty">No regime assessment yet.</div></div>`; return; }
  const dims = Object.entries(R.current.dimensions || {});
  const hist = [...R.history].reverse().slice(-96);
  const COL = {STRONG_UPTREND: "#1f63d6", WEAK_UPTREND: "#8fb3ef", STRONG_DOWNTREND: "#b3261e", WEAK_DOWNTREND: "#e8a09a", RANGE_BOUND: "#127a55",
               LOW_VOLATILITY: "#7cc4a6", HIGH_VOLATILITY: "#9a6300", BREAKOUT_TRANSITION: "#5b47c9", UNCERTAIN: "#c9d5e6"};
  const regs = ["STRONG_UPTREND", "WEAK_UPTREND", "STRONG_DOWNTREND", "WEAK_DOWNTREND", "RANGE_BOUND", "LOW_VOLATILITY", "HIGH_VOLATILITY", "BREAKOUT_TRANSITION", "UNCERTAIN"];
  v.innerHTML = `
  <div class="grid g21">
    <div class="card"><h3>Dimensions behind the current reading</h3><div class="sub">Only observed values are used; unavailable dimensions are shown as such and never estimated.</div>
      <div class="tbl"><table><thead><tr><th>Dimension</th><th>Value</th><th>Reading</th><th>Note</th></tr></thead><tbody>
      ${dims.map(([k, d]) => `<tr><td>${esc(k.replace(/_/g, " "))}</td><td class="n">${d.available ? esc(fmt(d.value)) : "—"}</td><td>${d.available ? chip("c-blue", d.reading) : chip("c-amber", "UNAVAILABLE")}</td><td class="small muted">${esc(d.note || "")}</td></tr>`).join("")}</tbody></table></div></div>
    <div class="card"><h3>Recent regimes</h3><div class="sub">Confirmed regime per evaluation (oldest → newest)</div>
      ${hist.length ? `<div class="timeline">${hist.map((h) => `<div title="${esc(h.ts)} ${esc(h.confirmed)}" style="background:${COL[h.confirmed] || "#ddd"}"></div>`).join("")}</div>` : `<div class="empty">No history yet</div>`}
      <div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px">${regs.map((r) => `<span class="small"><span style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${COL[r]}"></span> ${REG_LABEL(r)}</span>`).join("")}</div>
      <div class="lbl" style="margin-top:12px">Transitions</div>
      ${R.transitions.length ? R.transitions.map((t) => `<div class="inp"><span></span><div>${REG_LABEL(t.from)} → <b>${REG_LABEL(t.to)}</b></div><div class="v">${tm(t.ts)}</div></div>`).join("") : `<div class="muted small">No confirmed transitions recorded</div>`}
      <div class="banner blue" style="margin-top:12px">A new regime must be observed on ${R.current.confirmation_needed} consecutive evaluations before it replaces the confirmed one. A regime caused by missing or stale data (UNCERTAIN) applies immediately.</div></div>
  </div>
  <div class="card" style="margin-top:14px"><h3>How regimes influence strategy selection</h3><div class="sub">Blue = suitable, grey = conditional (reviewable, not auto-executed), blank = unsuitable. The strategy's own conditions always decide after this.</div>
    <div class="tbl"><table class="heat"><thead><tr><th>Strategy</th>${regs.map((r) => `<th>${REG_LABEL(r).replace(" ", "<br>")}</th>`).join("")}</tr></thead><tbody>
    ${Object.entries(R.matrix).map(([sid, m]) => `<tr><td class="l">${esc(m.name)}</td>${regs.map((r) => { const c = m.suitable.includes(r) ? "S" : m.conditional.includes(r) ? "C" : "U"; return `<td class="h-${c} ${r === R.current.confirmed ? "now" : ""}">${c === "S" ? "●" : c === "C" ? "○" : "·"}</td>`; }).join("")}</tr>`).join("")}</tbody></table></div></div>`;
}

/* ------------------------------------------------------------------ D · Opportunities */
function oppRows() {
  const f = S.oppFilter;
  return (S.opps.opportunities || []).filter((o) => (!f.stage || o.stage === f.stage) && (!f.q || (o.description + o.strategy).toLowerCase().includes(f.q.toLowerCase())));
}
function renderOpps(v) {
  const rows = oppRows().sort((a, b) => Object.keys(STAGE_TXT).indexOf(a.stage) - Object.keys(STAGE_TXT).indexOf(b.stage));
  v.innerHTML = `
  <div class="filters"><input class="search" id="q" placeholder="Search strategy or instrument" value="${esc(S.oppFilter.q)}">
    <select class="sel" id="stg"><option value="">All stages</option>${Object.entries(STAGE_TXT).map(([k, t]) => `<option value="${k}" ${S.oppFilter.stage === k ? "selected" : ""}>${t}</option>`).join("")}</select>
    <span class="muted">Run ${esc(S.opps.run_id || "—")} · ${tm(S.opps.as_of)} · tick up to 3 to compare</span></div>
  ${rows.length ? `<div class="tbl"><table><thead><tr><th></th><th>Stage</th><th>Strategy · instrument</th><th>Regime fit</th><th class="n">Net EV</th><th class="n">Max loss</th><th class="n">POP</th><th class="n">Capital</th><th>Data</th><th>Why</th></tr></thead><tbody>
  ${rows.map((o) => { const st = (o.checks || []).filter((c) => c.group === "data"); const bad = st.some((c) => c.status !== "PASS" && c.mode === "ENFORCED");
    return `<tr class="click" data-id="${esc(o.candidate_id)}"><td><input type="checkbox" class="cmp" data-id="${esc(o.candidate_id)}" ${S.compare.includes(o.candidate_id) ? "checked" : ""}></td>
    <td>${chip(STAGE_CHIP[o.stage], STAGE_TXT[o.stage])}</td><td><b>${esc(o.description)}</b><div class="muted small">${esc(o.strategy)}</div></td>
    <td>${chip(FIT_CHIP[o.regime_fit], o.regime_fit)}</td><td class="n">${inr(o.net_ev)}</td><td class="n">${inr(o.max_loss)}</td><td class="n">${pct(o.pop)}</td><td class="n">${inr(o.capital_required)}</td>
    <td>${bad ? chip("c-amber", "CHECK") : chip("c-green", "FRESH")}</td><td class="small" style="max-width:300px">${esc((o.blockers || []).join("; ") || o.rank_reason || "All conditions met")}</td></tr>`; }).join("")}</tbody></table></div>`
    : `<div class="card"><div class="empty">No candidates in the latest evaluation.${S.status && S.status.ibkr && !S.status.ibkr.connected ? "<br>IBKR is disconnected." : ""}</div></div>`}`;
  $("#q").oninput = (e) => { S.oppFilter.q = e.target.value; clearTimeout(renderOpps.t); renderOpps.t = setTimeout(() => { renderOpps(v); $("#q").focus(); }, 250); };
  $("#stg").onchange = (e) => { S.oppFilter.stage = e.target.value; renderOpps(v); };
  v.querySelectorAll("tr.click").forEach((tr) => tr.onclick = (ev) => { if (!ev.target.classList.contains("cmp")) openOpp(tr.dataset.id); });
  v.querySelectorAll(".cmp").forEach((b) => b.onchange = () => { const id = b.dataset.id;
    if (b.checked) { if (S.compare.length >= 3) { b.checked = false; return toast("Compare holds three"); } S.compare.push(id); } else S.compare = S.compare.filter((x) => x !== id);
    $("#n-cmp").textContent = S.compare.length; });
}

function stageBar(o) {
  const order = ["Suitable", "Signal", "Validated", "Approved for review", "Execution eligible"];
  const reached = {UNSUITABLE: 0, NO_SIGNAL: 1, REJECTED: 2, AWAITING_DATA: 2, VALIDATED: 3, APPROVED_FOR_REVIEW: 4, EXECUTION_ELIGIBLE: 5}[o.stage];
  const stopped = !["EXECUTION_ELIGIBLE"].includes(o.stage);
  return `<div class="stage">${order.map((s, i) => `<div class="${i < reached ? "done" : i === reached && stopped ? "stop" : ""}">${s}</div>`).join("")}</div>`;
}
function openOpp(id) {
  const o = (S.opps.opportunities || []).find((x) => x.candidate_id === id);
  if (!o) return;
  const grp = (t, arr) => arr.length ? `<details open><summary>${t} (${arr.length})</summary>${arr.map(chkRow).join("")}</details>` : "";
  const fails = (o.checks || []).filter((c) => c.blocks), wait = (o.checks || []).filter((c) => c.awaits);
  const passed = (o.checks || []).filter((c) => c.status === "PASS" && c.mode === "ENFORCED"), shadow = (o.checks || []).filter((c) => c.shadow_fail);
  $("#dh").innerHTML = `<div class="row"><div class="lbl">Candidate · ${esc(o.strategy)}</div><button class="btn ghost sm" style="margin-left:auto" id="x">Close</button></div>
    <h3 style="margin:6px 0 2px;font-size:16px">${esc(o.description)}</h3><div class="mono small muted">${esc(o.candidate_id)}</div>${stageBar(o)}`;
  $("#db").innerHTML = `
    ${(o.blockers || []).length ? `<div class="banner ${o.stage === "REJECTED" ? "red" : "amber"}"><b>Stops here because:</b> ${esc(o.blockers.join("; "))}</div>` : `<div class="banner blue">Every condition met${o.exec_rank ? ` · execution queue #${o.exec_rank}` : ""}.</div>`}
    <div class="kv"><div><span class="lbl">Entry net / unit</span><b>${num(o.entry_net)}</b></div><div><span class="lbl">Max loss</span><b>${inr(o.max_loss)}</b></div><div><span class="lbl">Net EV</span><b>${inr(o.net_ev)}</b></div>
      <div><span class="lbl">POP</span><b>${pct(o.pop)}</b></div><div><span class="lbl">Breach</span><b>${pct(o.breach)}</b></div><div><span class="lbl">Capital</span><b>${inr(o.capital_required)}</b></div></div>
    <div class="lbl" style="margin-top:12px">Legs</div>
    <div class="tbl"><table><thead><tr><th>Side</th><th>Contract</th><th class="n">Bid</th><th class="n">Ask</th><th class="n">Delta</th><th class="n">Age</th></tr></thead><tbody>
    ${o.legs.map((l) => `<tr><td>${l.side}</td><td class="mono">${l.strike ? l.strike + (l.right || "") : esc(l.symbol || l.sec_type)} ${esc(String(l.expiry || "").slice(0, 10))}</td><td class="n">${num(l.bid)}</td><td class="n">${num(l.ask)}</td><td class="n">${num(l.delta, 3)}</td><td class="n">${l.quote_age_s == null ? "—" : l.quote_age_s + "s"}</td></tr>`).join("")}</tbody></table></div>
    <div class="lbl" style="margin-top:12px">Exit plan</div><div class="tbl"><table><tbody>${Object.entries(o.exit_plan || {}).map(([k, x]) => `<tr><td class="muted">${esc(k.replace(/_/g, " "))}</td><td class="mono">${esc(fmt(x))}</td></tr>`).join("") || `<tr><td class="muted">No exit plan</td></tr>`}</tbody></table></div>
    ${o.metrics && o.metrics.selection_explanation ? `<div class="lbl" style="margin-top:12px">Why this structure</div><ul class="ev">${o.metrics.selection_explanation.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}
    ${grp("Failed (enforced)", fails)}${grp("Awaiting data", wait)}${grp("Portfolio risk checks", o.risk_checks || [])}${grp("Shadow flags", shadow)}
    <details><summary>Passed (${passed.length})</summary>${passed.map(chkRow).join("")}</details>
    <div class="lbl" style="margin-top:10px">Ranking</div><p class="small">${esc(o.rank_reason || "Not ranked")}</p>`;
  $("#drawer").classList.add("open");
  $("#x").onclick = () => $("#drawer").classList.remove("open");
}

/* ------------------------------------------------------------------ E · Compare */
function renderCompare(v) {
  const cs = S.compare.map((id) => (S.opps.opportunities || []).find((o) => o.candidate_id === id)).filter(Boolean);
  if (cs.length < 2) { v.innerHTML = `<div class="card"><div class="empty">Tick two or three candidates in <b>Opportunities</b> to compare risk, payoff, regime fit, capital, liquidity and validation side by side.</div></div>`; return; }
  const rows = [["Stage", (o) => chip(STAGE_CHIP[o.stage], STAGE_TXT[o.stage])], ["Strategy", (o) => esc(o.strategy)], ["Instrument", (o) => esc(o.instrument)],
    ["Regime fit", (o) => chip(FIT_CHIP[o.regime_fit], o.regime_fit)], ["Net EV", (o) => inr(o.net_ev)], ["Max loss", (o) => inr(o.max_loss)],
    ["Net EV / max loss", (o) => num(o.rank_key, 4)], ["POP", (o) => pct(o.pop)], ["Capital required", (o) => inr(o.capital_required)],
    ["Defined risk", (o) => o.defined_risk ? "yes" : "no"], ["Failed checks", (o) => esc((o.checks || []).filter((c) => c.blocks).map((c) => c.label).join("; ") || "none")],
    ["Risk blockers", (o) => esc((o.risk_checks || []).filter((c) => c.blocks).map((c) => c.label).join("; ") || "none")], ["Blocked by", (o) => esc((o.blockers || []).join("; ") || "nothing")]];
  v.innerHTML = `<div class="card"><h3>Side-by-side</h3><div class="sub">Hard checks decide first; ranking (net EV per rupee of maximum loss) only orders candidates that passed.</div>
    <div class="tbl"><table><thead><tr><th>Field</th>${cs.map((o) => `<th>${esc(o.description)}</th>`).join("")}</tr></thead><tbody>
    ${rows.map(([k, f]) => `<tr><td class="muted">${k}</td>${cs.map((o) => `<td>${f(o)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
    <div class="row" style="margin-top:10px"><button class="btn ghost sm" id="clr">Clear selection</button></div></div>`;
  $("#clr").onclick = () => { S.compare = []; renderCompare(v); $("#n-cmp").textContent = 0; };
}

/* ------------------------------------------------------------------ F · Execution & Decisions */
function renderExec(v) {
  const st = S.status || {};
  const X = S.exec;
  const decs = X.decisions.filter((d) => !S.decFilter || d.outcome === S.decFilter || d.stage === S.decFilter);
  const outcomes = [...new Set(X.decisions.map((d) => d.outcome))];
  v.innerHTML = `
  <div class="grid g2">
    <div class="card"><h3>Automatic execution</h3><div class="sub">Trades that pass every condition are submitted to IBKR without manual approval. These controls stop or limit that.</div>
      <div class="kv"><div><span class="lbl">Effective mode</span><b>${esc(st.execution_mode)}</b></div><div><span class="lbl">Requested</span><b>${esc(st.requested_mode)}</b></div><div><span class="lbl">Paper lifecycle verified</span><b>${st.paper_lifecycle_verified ? "yes" : "no"}</b></div></div>
      <div class="row" style="margin-top:12px;flex-wrap:wrap">
        <button class="btn ${st.kill_switch ? "" : "danger"}" id="kill">${st.kill_switch ? "Release kill switch" : "Kill switch: stop new entries"}</button>
        <select class="sel" id="mode"><option>DISABLED</option><option>PAPER</option><option>LIVE</option></select><button class="btn ghost" id="setmode">Request mode</button>
        <button class="btn ghost" id="cancel">Cancel all working orders</button><button class="btn danger" id="flat">Emergency flatten</button></div>
      <div class="lbl" style="margin-top:12px">Entry gates right now</div>
      ${(st.entry_gates || []).length ? st.entry_gates.map((g) => `<div class="inp"><span class="dot no"></span><div>${esc(g)}</div><div></div></div>`).join("") : `<div class="inp"><span class="dot ok"></span><div>Entries allowed</div><div></div></div>`}
      <details><summary>Admin token</summary><input class="search" id="tok" placeholder="X-FinFlock-Token (only if the server sets one)"><button class="btn ghost sm" id="savetok">Save</button></details></div>
    <div class="card"><h3>Orders</h3><div class="sub">Every order the engine sent, with its idempotency reference</div>
      ${X.orders.length ? `<div class="tbl" style="max-height:330px"><table><thead><tr><th>Time</th><th>Ref</th><th>Purpose</th><th>Mode</th><th>Status</th><th class="n">Limit</th><th class="n">Filled</th></tr></thead><tbody>
      ${X.orders.map((o) => `<tr><td>${tm(o.ts)}</td><td class="mono small">${esc(o.order_ref)}</td><td>${esc(o.purpose)}</td><td>${chip(o.mode === "LIVE" ? "c-red" : "c-blue", o.mode)}</td><td>${esc(o.status)}</td><td class="n">${num(o.limit_price)}</td><td class="n">${num(o.filled, 0)}</td></tr>`).join("")}</tbody></table></div>`
        : `<div class="empty">No orders yet.</div>`}</div>
  </div>
  <div class="card" style="margin-top:14px"><div class="row"><h3>Decision log</h3><span class="muted small" style="margin-left:8px">regime → strategy → candidate → checks → execution → management</span>
    <select class="sel" id="df" style="margin-left:auto"><option value="">All outcomes</option>${outcomes.map((o) => `<option ${S.decFilter === o ? "selected" : ""}>${esc(o)}</option>`).join("")}</select></div>
    ${decs.length ? `<div class="tbl" style="max-height:420px;margin-top:8px"><table><thead><tr><th>Time</th><th>Strategy</th><th>Stage</th><th>Outcome</th><th>Reason</th></tr></thead><tbody>
    ${decs.slice(0, 250).map((d) => `<tr><td>${tm(d.ts)}</td><td>${esc(d.strategy || "—")}</td><td>${esc(d.stage)}</td><td>${esc(d.outcome)}</td><td class="small">${esc(d.reason || "")}</td></tr>`).join("")}</tbody></table></div>` : `<div class="empty">No decisions recorded yet.</div>`}</div>`;
  $("#mode").value = st.requested_mode || "DISABLED";
  $("#kill").onclick = async () => { const r = await post("/api/control/kill-switch", {on: !st.kill_switch}); toast(r.ok ? "Kill switch " + (r.kill_switch ? "ON" : "OFF") : r.error); await loadStatus(); render(); };
  $("#setmode").onclick = async () => { const r = await post("/api/control/execution-mode", {mode: $("#mode").value}); toast(r.ok ? `Requested ${r.requested}; effective ${r.effective[0]}` : r.error); await loadStatus(); render(); };
  $("#cancel").onclick = async () => { if (!confirm("Cancel every working engine order at IBKR?")) return; const r = await post("/api/control/cancel-all"); toast(r.ok ? "Cancel requests sent" : r.error); render(); };
  $("#flat").onclick = async () => { if (prompt('Type FLATTEN to cancel orders and close every open engine position') !== "FLATTEN") return; const r = await post("/api/control/flatten", {confirm: "FLATTEN"}); toast(r.ok ? "Flatten submitted; kill switch ON" : r.error); await loadStatus(); render(); };
  $("#df").onchange = (e) => { S.decFilter = e.target.value; renderExec(v); };
  $("#savetok").onclick = () => { try { localStorage.setItem("ff_token", $("#tok").value); toast("Token saved in this browser"); } catch (e) { toast("Browser storage unavailable"); } };
}

/* ------------------------------------------------------------------ G · Portfolio & History */
function renderPortfolio(v) {
  const P = S.port;
  const a = P.account || {};
  const open = P.engine_positions.filter((p) => ["OPEN", "PENDING_ENTRY", "PENDING_EXIT"].includes(p.status));
  const closed = P.engine_positions.filter((p) => ["CLOSED", "PARTIALLY_CLOSED"].includes(p.status));
  v.innerHTML = `
  <div class="card"><h3>Account (IBKR)</h3>${P.account ? `<div class="kv" style="grid-template-columns:repeat(5,1fr)">${["NetLiquidation", "AvailableFunds", "BuyingPower", "InitMarginReq", "UnrealizedPnL"].map((k) => `<div><span class="lbl">${k.replace(/([A-Z])/g, " $1")}</span><b>${inr(a[k])}</b></div>`).join("")}</div>` : `<div class="empty">Account data appears once IBKR is connected.</div>`}</div>
  <div class="grid g2" style="margin-top:14px">
    <div class="card"><h3>Engine positions</h3><div class="sub">Opened by this engine; labelled PAPER or LIVE</div>
      ${open.length ? `<div class="tbl"><table><thead><tr><th>Strategy</th><th>Status</th><th>Mode</th><th>Opened</th><th class="n">Entry</th><th class="n">Max loss</th></tr></thead><tbody>${open.map((p) => `<tr><td>${esc(p.strategy)}</td><td>${esc(p.status)}</td><td>${esc(p.mode || "—")}</td><td>${tm(p.opened_at)}</td><td class="n">${num(p.entry_net)}</td><td class="n">${inr(p.max_loss)}</td></tr>`).join("")}</tbody></table></div>` : `<div class="empty">No open engine positions.</div>`}</div>
    <div class="card"><h3>Broker positions</h3><div class="sub">Everything IBKR reports for the account, including positions not opened by this engine</div>
      ${P.broker_positions.length ? `<div class="tbl"><table><thead><tr><th>Contract</th><th>Type</th><th class="n">Position</th><th class="n">Avg cost</th></tr></thead><tbody>${P.broker_positions.map((b) => `<tr><td class="mono small">${esc(b.symbol)}</td><td>${esc(b.sec_type)}</td><td class="n">${num(b.position, 0)}</td><td class="n">${num(b.avg_cost)}</td></tr>`).join("")}</tbody></table></div>` : `<div class="empty">No broker positions reported.</div>`}</div>
  </div>
  <div class="card" style="margin-top:14px"><h3>Strategy-level results</h3><div class="sub">${esc(P.note)}</div>
    ${P.performance.length ? `<div class="tbl"><table><thead><tr><th>Strategy</th><th>Mode</th><th class="n">Closed trades</th><th class="n">Win rate</th><th class="n">Net P&amp;L</th></tr></thead><tbody>${P.performance.map((r) => `<tr><td>${esc(r.strategy)}</td><td>${chip(r.mode === "LIVE" ? "c-red" : "c-blue", r.mode || "—")}</td><td class="n">${r.trades}</td><td class="n">${pct(r.wins / r.trades, 0)}</td><td class="n">${inr(r.net_pnl)}</td></tr>`).join("")}</tbody></table></div>` : `<div class="empty">No closed engine trades yet.</div>`}
    ${closed.length ? `<details><summary>Closed positions (${closed.length})</summary><div class="tbl"><table><thead><tr><th>Strategy</th><th>Opened</th><th>Closed</th><th class="n">Realised</th></tr></thead><tbody>${closed.map((p) => `<tr><td>${esc(p.strategy)}</td><td>${tm(p.opened_at)}</td><td>${tm(p.closed_at)}</td><td class="n">${inr(p.realised_pnl)}</td></tr>`).join("")}</tbody></table></div></details>` : ""}</div>`;
}

/* ------------------------------------------------------------------ boot */
document.querySelectorAll(".tab").forEach((t) => t.onclick = () => { S.tab = t.dataset.tab; render(); });
document.querySelectorAll(".nav[data-ext]").forEach((n) => n.onclick = () => toast(`${n.dataset.ext} is an existing terminal module`));
$("#btn-eval").onclick = async () => { $("#btn-eval").disabled = true; const r = await post("/api/evaluate"); $("#btn-eval").disabled = false; toast(r.ok ? "Evaluation complete" : r.error); await loadStatus(); render(); };
$("#btn-connect").onclick = async () => { const r = await post("/api/ibkr/connect"); toast(r.ok ? "IBKR connected" : "IBKR: " + (r.error || "failed")); await loadStatus(); render(); };
(async function boot() {
  const q = new URLSearchParams(location.search);
  if (q.get("tab")) S.tab = q.get("tab");
  if (q.get("strategy")) S.selStrategy = q.get("strategy");
  await loadStatus();
  await render();
  if (q.get("cmp")) { S.compare = q.get("cmp").split(","); if (S.tab === "compare") render(); }
  if (q.get("open")) { S.opps = S.opps || await get("/api/opportunities"); openOpp(q.get("open") === "first" ? (S.opps.opportunities.find((o) => o.stage === "EXECUTION_ELIGIBLE") || S.opps.opportunities[0] || {}).candidate_id : q.get("open")); }
  setInterval(loadStatus, 15000);
  setInterval(() => { if (!$("#drawer").classList.contains("open")) render(); }, 60000);
})();
