/* Kenari Planning Desk — dashboard client. Vanilla JS, no build step.
   Every string that comes from the simulator or a message is escaped before it touches the DOM. */
(function () {
  "use strict";
  const DEMO = window.DEMO_DATA || null;
  const S = {
    me: null, st: null, tab: "orders", ofilter: "all", mfilter: "focus", q: "", open: new Set(),
    compareWith: null, versionCache: {}, live: "off", prevProj: {}, flashed: new Set(), audit: []
  };
  const $ = (sel, el = document) => el.querySelector(sel);
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const rm = (n) => "RM " + Math.round(n || 0).toLocaleString("en-MY");
  const fmt = (n) => Math.round(n || 0).toLocaleString("en-MY");
  const canAct = () => !DEMO && S.me && (S.me.role === "planner" || S.me.role === "admin");

  // ------------------------------------------------------------------ api
  async function api(path, opts = {}) {
    if (DEMO) return demoApi(path, opts);
    const r = await fetch(path, Object.assign({ credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "kenari" } }, opts));
    if (r.status === 401) { S.me = null; renderLogin(); throw new Error("login required"); }
    const body = r.status === 304 ? null : await r.json().catch(() => ({}));
    if (!r.ok) throw Object.assign(new Error(body && body.error || ("HTTP " + r.status)), { body });
    return body;
  }
  function demoApi(path) {
    if (path === "/api/me") return Promise.resolve({ name: "demo", role: "viewer" });
    if (path === "/api/state") return Promise.resolve(DEMO.state);
    if (path === "/api/audit") return Promise.resolve(DEMO.audit || []);
    const m = path.match(/\/api\/version\/(\d+)/);
    if (m) return Promise.resolve(DEMO.versions[m[1]]);
    toast("This is a saved snapshot, so actions are switched off. Run the service to plan live.");
    return Promise.reject(new Error("demo"));
  }
  const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body || {}) });

  // ------------------------------------------------------------------ boot
  async function boot() {
    try { S.me = await api("/api/me"); } catch (e) { if (!S.me) return; }
    await refresh();
    if (!DEMO) connect();
  }
  async function refresh(note) {
    const st = await api("/api/state");
    if (!st) return;
    const prev = S.st && S.st.latest;
    S.st = st;
    if (prev && st.latest && prev.version !== st.latest.version) markChanges(prev, st.latest);
    if (prev && st.latest && prev.day !== st.latest.day) { S.compareWith = null; S.versionCache = {}; }
    if (S.tab === "changes") { S.versionCache[st.latest && st.latest.version] = st.latest; await defaultCompare(); }
    if (st.latest) S.versionCache[st.latest.version] = st.latest;
    if (S.tab === "changes") { try { S.audit = await api("/api/audit"); } catch (e) { /* viewer may lack */ } }
    render();
    if (note) toast(note);
  }
  function markChanges(prev, cur) {
    const before = {};
    ((prev.views || {}).orders || []).forEach((o) => { before[o.id] = o.projected + "|" + o.status; });
    S.flashed = new Set(((cur.views || {}).orders || []).filter((o) => before[o.id] !== o.projected + "|" + o.status).map((o) => o.id));
  }
  function connect() {
    const es = new EventSource("/api/stream");
    es.onopen = () => { S.live = "on"; renderLive(); };
    es.onerror = () => { S.live = "off"; renderLive(); };
    es.addEventListener("job", (e) => { const d = JSON.parse(e.data); S.live = d.status === "running" || d.status === "queued" ? "busy" : "on"; renderLive(); });
    es.addEventListener("plan", (e) => { const d = JSON.parse(e.data); S.live = "on"; refresh(`Plan v${d.version} ready in ${fmt(d.ms)} ms (${d.reason})`); });
    es.addEventListener("committed", (e) => { const d = JSON.parse(e.data); refresh(`Day ${d.day} plan committed by ${d.by}`); });
    es.addEventListener("sim", (e) => {
      const d = JSON.parse(e.data);
      if (d.event === "event_injected") toast(`New ${String(d.data.type || "event").replace("_", " ")} received. Replanning.`);
      if (d.event === "plan_missed") toast("The simulator ran a day with no plan. Check the clock settings.");
    });
    es.addEventListener("finished", () => refresh("Scenario finished. See the final report under What changed."));
  }

  // ------------------------------------------------------------------ helpers on data
  const L = () => (S.st && S.st.latest) || null;
  const V = () => (L() && L().views) || null;
  function dayShort(d) {
    const cal = (V() && V().calendar) || {};
    const lbl = cal[d] || cal[String(d)];
    return lbl ? lbl.split(" ").slice(0, 3).join(" ") : "";
  }
  function dayTag(d, withDate = true) { return `Day ${d}` + (withDate && dayShort(d) ? `<span class="sub">${esc(dayShort(d))}</span>` : ""); }
  function productOf(orderId) { const o = ((V() || {}).orders || []).find((x) => x.id === orderId); return o ? o.product : "?"; }

  // ------------------------------------------------------------------ login
  function renderLogin(msg) {
    document.title = "Sign in · Kenari Planning Desk";
    $("#app").innerHTML = `
      <form class="login" id="loginForm">
        <h1>Kenari Planning Desk</h1>
        <p>Sign in with your access token. Your administrator gives you one; demo tokens are printed when the service starts.</p>
        <label for="tok" class="muted">Access token</label>
        <input id="tok" type="password" autocomplete="current-password" required>
        <div class="err" id="loginErr">${esc(msg || "")}</div>
        <button class="btn ok" type="submit">Sign in</button>
      </form>`;
    $("#tok").focus();
    $("#loginForm").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const r = await fetch("/api/login", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token: $("#tok").value }) });
        if (!r.ok) { $("#loginErr").textContent = "That token was not accepted. Check it and try again."; return; }
        boot();
      } catch (err) { $("#loginErr").textContent = "The planner service is not reachable."; }
    };
  }

  function finalReport(fin) {
    const c = fin.cost || {}, k = fin.kpi || {};
    const rows = [["Late penalty", c.late_penalty], ["Expedite", c.expedite], ["Holding", c.holding], ["Overtime", c.overtime], ["Waste", c.waste], ["Obsolete stock", c.obsolete]];
    return `<section class="final" style="max-width:640px">
      <h2>Run finished: ${esc(fin.scenario || "")}</h2>
      <p>Final total cost <strong>${rm(fin.total_cost)}</strong>. ${esc(k.orders_done)} of ${esc(k.orders_total)} orders done, ${esc(k.on_time_pct)}% on time,
        ${esc(k.shortage_events)} material shortages, ${esc(k.idle_minutes_lost)} idle minutes lost.</p>
      <table><thead><tr><th>Cost</th><th style="text-align:right">RM</th></tr></thead><tbody>
        ${rows.map(([n, v]) => `<tr><td>${n}</td><td style="text-align:right">${rm(v || 0)}</td></tr>`).join("")}
      </tbody></table>
      <p class="empty">To start again at Day 1, run <code>py tools\\restart_run.py</code>.</p>
    </section>`;
  }

  // ------------------------------------------------------------------ render
  function render() {
    const st = S.st, lt = L();
    document.title = lt ? `Day ${lt.day} · Kenari Planning Desk` : "Kenari Planning Desk";
    if (!lt) {
      const fin = st && st.finished;
      const body = fin ? finalReport(fin)
        : `<p class="empty">Waiting for the first plan. The service replans as soon as it can reach the simulator.</p>`;
      $("#app").innerHTML = topBar() + `<div class="main">${body}</div>`;
      bindTop();
      return;
    }
    $("#app").innerHTML = topBar() + banners() + lineStrip() + `
      <div class="body">
        <main class="main">${kpis()}${tabs()}<div id="tabBody">${tabBody()}</div></main>
        <aside class="rail">${decisions()}${whyPanel()}${inbox()}</aside>
      </div>`;
    bindTop(); bindMain(); bindRail();
    S.flashed = new Set();
  }

  function topBar() {
    const lt = L(), st = S.st || {};
    const meta = (lt && lt.briefing_meta) || {};
    const fin = st.finished;
    const committed = st.committed;
    const day = lt ? lt.day : (st.day || "–");
    const label = meta.calendar ? meta.calendar.replace(/^Day \d+ \(|\)$/g, "") : "";
    const vtxt = lt ? `Plan v${lt.version} at ${esc(lt.created || "")}` : fin ? "Final report" : "No plan yet";
    return `
      <header class="top">
        <div class="brand"><h1>Kenari Planning Desk</h1></div>
        <div class="day"><strong>${fin ? "Run finished" : `Day ${esc(day)}${meta.last_day ? ` of ${esc(meta.last_day)}` : ""}`}</strong><small>${fin ? `${esc(fin.kpi ? fin.kpi.on_time_pct + "% on time" : "")}` : esc(label)}</small></div>
        <div class="day"><strong style="font-size:16px">${vtxt}</strong><small>${lt ? `replanned in ${fmt(lt.timing_ms && lt.timing_ms.total)} ms` : ""}</small></div>
        <span class="live ${S.live}" id="live"><i></i><span>${S.live === "busy" ? "Replanning" : S.live === "on" ? "Live" : DEMO ? "Snapshot" : "Offline"}</span></span>
        <div class="spacer"></div>
        <div class="cost"><strong>${rm(fin ? fin.total_cost : meta.cost_so_far)}</strong><small>${fin ? "final total cost" : "cost so far"}</small></div>
        ${canAct() ? `<label class="switch" title="Commit each plan automatically when nothing is waiting for approval"><input type="checkbox" id="auto" ${st.autopilot ? "checked" : ""}> Autopilot</label>` : ""}
        <button class="btn ghost" id="replan" ${canAct() ? "" : "disabled"}>Replan now</button>
        <button class="btn primary" id="commit" ${canAct() && lt && !committed && !fin ? "" : "disabled"}>${fin ? "Run finished" : committed ? `Day ${esc(day)} committed` : `Commit Day ${esc(day)} plan`}</button>
        ${S.me ? `<button class="btn ghost small" id="logout" title="Signed in as ${esc(S.me.name)} (${esc(S.me.role)})">${esc(S.me.name)}</button>` : ""}
      </header>`;
  }
  function renderLive() { const el = $("#live"); if (el) { el.className = "live " + S.live; el.lastChild.textContent = S.live === "busy" ? "Replanning" : S.live === "on" ? "Live" : "Offline"; } }

  function banners() {
    const lt = L(), st = S.st, out = [];
    if (lt.fallback) out.push(`<div class="banner stop">The planning engine failed (${esc(lt.error || "")}), so this is the simple fallback plan. Check it before committing, or press Replan now.</div>`);
    const verrs = (lt.validation || {}).errors || [];
    if (verrs.length) out.push(`<div class="banner stop">This plan failed validation and cannot be committed: ${esc(verrs.slice(0, 3).join("; "))}</div>`);
    const held = (lt.approvals || []).filter((a) => a.held);
    if (held.length) out.push(`<div class="banner">${held.length} item${held.length > 1 ? "s are" : " is"} held until you approve ${held.length > 1 ? "them" : "it"}. The plan below leaves ${held.length > 1 ? "them" : "it"} out.</div>`);
    if (st.committed) out.push(`<div class="banner ok">Day ${esc(lt.day)} plan v${esc(st.committed.version)} was committed by ${esc(st.committed.by)} at ${esc(st.committed.at)}. The next plan appears when the simulator starts the next day.</div>`);
    return out.join("");
  }

  // ---- the line strip
  function lineStrip() {
    const v = V();
    if (!v) return "";
    return `<section class="line" aria-label="Production line status">${v.stations.map(stationCell).join("")}</section>`;
  }
  function stationCell(s) {
    const scale = s.capacity + 120;
    const loadPct = Math.min(100, (s.planned_today / scale) * 100);
    const lossPct = (s.loss_today / scale) * 100;
    const lossLeft = ((s.capacity - s.loss_today) / scale) * 100;
    const otPct = (s.overtime / scale) * 100;
    const basePct = (s.capacity / scale) * 100;
    let status;
    if (s.status === "DOWN") status = `Down${s.back_on ? `, back ${esc(dayShortOr(s.back_on))}` : ""}`;
    else if (s.status === "DEGRADED") status = `Reduced, ${fmt(s.loss_today)} min lost${s.back_on ? `, normal ${esc(dayShortOr(s.back_on))}` : ""}`;
    else if (s.back_on) {
      const lossDay = (s.days.find((d) => d.loss > 0) || {}).day;
      status = `Running. Loses ${fmt((s.days.find((d) => d.loss > 0) || {}).loss)} min on Day ${esc(lossDay)}`;
    } else status = s.planned_today ? "Running" : "Running, nothing planned";
    const groups = [];
    (s.runs || []).forEach((r) => {
      const p = productOf(r.order);
      const g = groups[groups.length - 1];
      if (g && g.p === p) g.q += r.qty; else groups.push({ p, q: r.qty });
    });
    const chips = groups.slice(0, 4).map((g) => `<span class="chip">${esc(g.p)} ${fmt(g.q)}</span>`).join("") + (groups.length > 4 ? `<span class="chip plain">+${groups.length - 4}</span>` : "");
    return `
      <div class="st" title="${esc(s.name)}">
        <div class="st-head"><span class="andon ${esc(s.status)}" aria-hidden="true"></span><span class="st-id">${esc(s.id)}</span><span class="st-name">${esc(s.name)}</span></div>
        <div class="st-status ${esc(s.status)}">${status}</div>
        <div class="meter" role="img" aria-label="${fmt(s.planned_today)} of ${fmt(s.cap_today)} minutes planned">
          ${s.loss_today ? `<span class="loss" style="left:${lossLeft}%;right:${100 - basePct}%"></span>` : ""}
          ${s.overtime ? `<span class="ot" style="left:${basePct}%;width:${otPct}%"></span>` : ""}
          <span class="load" style="width:${loadPct}%"></span>
        </div>
        <div class="st-nums"><span><b>${fmt(s.planned_today)}</b> of ${fmt(s.cap_today)} min</span>${s.overtime ? `<span class="chip gold">OT +${fmt(s.overtime)}</span>` : ""}</div>
        <div class="st-runs">${chips || `<span class="faint" style="font-size:12.5px">No runs</span>`}</div>
      </div>`;
  }
  function dayShortOr(d) { const s = dayShort(d); return s ? s : `Day ${d}`; }

  // ---- KPIs and tabs
  function kpis() {
    const k = V().kpi, meta = L().briefing_meta || {};
    return `<div class="kpis">
      <div class="kpi"><strong>${fmt(k.open_orders)}</strong><span>open orders</span></div>
      <div class="kpi ${k.late ? "bad" : ""}"><strong>${fmt(k.late)}</strong><span>late or will be late</span></div>
      <div class="kpi ${k.projected_penalty ? "bad" : ""}"><strong>${rm(k.projected_penalty)}</strong><span>late penalty expected to Day ${esc(meta.last_day || "")}</span></div>
      <div class="kpi ${k.shortages ? "warn" : ""}"><strong>${fmt(k.shortages)}</strong><span>materials running short</span></div>
      <div class="kpi"><strong>${fmt(k.overtime_min)} min</strong><span>overtime in this plan</span></div>
      <div class="kpi"><strong>${fmt(k.purchases)}</strong><span>purchases${k.expedites ? `, ${k.expedites} expedited` : ""}</span></div>
    </div>`;
  }
  function tabs() {
    const k = V().kpi;
    const nf = (L().today_facts || L().new_facts || []).filter((f) => f.kind !== "info").length;
    const t = [["orders", "Orders", k.late, true], ["materials", "Materials", k.shortages, true], ["stations", "Stations", null], ["changes", "What changed", nf, false]];
    return `<div class="tabs" role="tablist">${t.map(([id, name, n, alert]) =>
      `<button class="tab" role="tab" data-tab="${id}" aria-selected="${S.tab === id}">${name}${n ? `<span class="count ${alert ? "alert" : ""}">${n}</span>` : ""}</button>`).join("")}</div>`;
  }
  function tabBody() {
    return { orders: ordersView, materials: materialsView, stations: stationsView, changes: changesView }[S.tab]();
  }

  // ---- Orders (job queue)
  function ordersView() {
    const v = V();
    let rows = v.orders.slice();
    const f = S.ofilter;
    if (f === "late") rows = rows.filter((o) => o.status === "late");
    if (f === "risk") rows = rows.filter((o) => o.status !== "on_track");
    if (f === "rush") rows = rows.filter((o) => o.rush || o.penalty >= 1000);
    if (f === "today") rows = rows.filter((o) => Object.keys(o.today || {}).length);
    if (S.q) rows = rows.filter((o) => (o.id + " " + o.product).toLowerCase().includes(S.q.toLowerCase()));
    const filt = [["all", "All"], ["late", "Late"], ["risk", "Late or at risk"], ["rush", "Rush"], ["today", `In Day ${L().day} plan`]];
    return `
      <div class="filters">${filt.map(([id, n]) => `<button class="filter" data-of="${id}" aria-pressed="${f === id}">${n}</button>`).join("")}
        <input type="search" id="q" placeholder="Find order or product" value="${esc(S.q)}" aria-label="Find order or product"></div>
      <div class="table-wrap"><table>
        <thead><tr><th>Order</th><th class="num">Qty</th><th>Due</th><th>Progress through its stations</th><th>Expected finish</th><th>Why</th><th>Day ${esc(L().day)} plan</th></tr></thead>
        <tbody>${rows.map(orderRow).join("") || `<tr><td colspan="7" class="empty">No orders match this filter.</td></tr>`}</tbody>
      </table></div>`;
  }
  function orderRow(o) {
    const cls = o.status === "late" ? "row-late" : o.status === "at_risk" ? "row-risk" : "";
    const finish = o.projected == null ? `<span class="late-text">Not before Day ${esc((L().briefing_meta || {}).last_day || 25)}</span>` :
      o.late_days ? `<span class="late-text">Day ${o.projected}, ${o.late_days} day${o.late_days > 1 ? "s" : ""} late</span>` :
        o.status === "at_risk" ? `<span class="risk-text">Day ${o.projected}, on the due day</span>` : `<span class="ok-text">Day ${o.projected}</span>`;
    const plan = Object.entries(o.today || {}).map(([s, q]) => `<span class="chip">${esc(s)} ${fmt(q)}</span>`).join(" ");
    const open = S.open.has("o:" + o.id);
    return `
      <tr class="clickable ${cls} ${S.flashed.has(o.id) ? "flash" : ""}" data-open="o:${esc(o.id)}" aria-expanded="${open}">
        <td><span class="oid">${esc(o.id)}</span><span class="sub">${esc(o.product)}</span></td>
        <td class="num">${fmt(o.qty)}</td>
        <td>${dayTag(o.due)}<span class="sub">${rm(o.penalty)}/day ${o.rush ? `<span class="chip stop">Rush</span>` : ""}</span></td>
        <td>${track(o)}</td>
        <td>${finish}</td>
        <td class="why">${esc(o.why || (o.status === "on_track" ? "" : ""))}</td>
        <td>${plan || `<span class="faint">Nothing</span>`}</td>
      </tr>
      ${open ? `<tr class="detail"><td colspan="7">${orderDetail(o)}</td></tr>` : ""}`;
  }
  function track(o) {
    return `<div class="track" role="img" aria-label="${esc(o.route.map((s) => s + " " + o.done[s] + " of " + o.qty).join(", "))}">${o.route.map((s) => {
      const done = Math.min(100, (o.done[s] / o.qty) * 100);
      const plan = Math.min(100 - done, ((o.today || {})[s] || 0) / o.qty * 100);
      return `<div class="seg ${done >= 100 ? "done" : ""}"><div class="bar"><i style="width:${done}%"></i>${plan > 0 ? `<b style="left:${done}%;width:${plan}%"></b>` : ""}</div><small>${esc(s)}</small></div>`;
    }).join("")}</div>`;
  }
  function orderDetail(o) {
    return `<div style="display:flex;gap:32px;flex-wrap:wrap;font-size:13.5px">
      <div><strong>Units done per station</strong><br>${o.route.map((s) => `${esc(s)}: ${fmt(o.done[s])} of ${fmt(o.qty)}`).join("<br>")}</div>
      <div><strong>Received</strong><br>Day ${esc(o.received)}<br><br><strong>Penalty if late</strong><br>${rm(o.penalty)} per day</div>
      <div style="max-width:420px"><strong>Outlook</strong><br>${o.late_days ? esc(`Expected ${o.late_days} day(s) late: ${o.why}. Cost if nothing changes: ${rm(o.late_days * o.penalty)}.`) : "Expected on time with the current plan."}</div>
    </div>`;
  }

  // ---- Materials
  function materialsView() {
    const v = V();
    let rows = v.materials.slice();
    const f = S.mfilter;
    if (f === "focus") rows = rows.filter((m) => m.first_short || m.buying.length || m.ecn.length || m.on_order.some((p) => p.delayed));
    if (f === "short") rows = rows.filter((m) => m.first_short);
    if (f === "buy") rows = rows.filter((m) => m.buying.length);
    if (f === "delay") rows = rows.filter((m) => m.on_order.some((p) => p.delayed));
    if (f === "ecn") rows = rows.filter((m) => m.ecn.length);
    rows.sort((a, b) => (a.first_short || 99) - (b.first_short || 99) || b.buying.length - a.buying.length || a.id.localeCompare(b.id));
    const filt = [["focus", "Needs attention"], ["short", "Running short"], ["buy", "Buying now"], ["delay", "Delayed deliveries"], ["ecn", "Engineering changes"], ["all", "All 35"]];
    const h = v.horizon;
    return `
      <div class="filters">${filt.map(([id, n]) => `<button class="filter" data-mf="${id}" aria-pressed="${f === id}">${n}</button>`).join("")}</div>
      <p class="legend"><span><i style="background:var(--mask-2)"></i>Stock for orders we have</span><span><i style="background:var(--gold)"></i>Including expected new orders</span><span><i style="background:var(--stop-tint);border:1px solid #EDB9B2"></i>Below zero means production stops</span><span>Chart covers Day ${h[0]} to Day ${h[h.length - 1]}</span></p>
      <div class="table-wrap"><table>
        <thead><tr><th>Material</th><th class="num">In stock</th><th class="num">Needed, next 10 days</th><th>On order (real arrival)</th><th>Projected stock</th><th>Runs short</th><th>Buying now</th></tr></thead>
        <tbody>${rows.map(matRow).join("") || `<tr><td colspan="7" class="empty">Nothing needs attention. Every material is covered for the next 10 days.</td></tr>`}</tbody>
      </table></div>`;
  }
  function matRow(m) {
    const open = S.open.has("m:" + m.id);
    const pos = m.on_order.map((p) => `<span class="po">${fmt(p.qty)} ${p.delayed ? `<span class="strike">Day ${p.promised}</span> <span class="delay">Day ${p.expected}</span>` : `Day ${p.expected}`} <span class="faint">${esc(p.supplier === "KLTRADE" ? "KL Trade" : "Pacific Asia")}</span></span>`).join("") || `<span class="faint">None</span>`;
    const buys = m.buying.map((b) => `<span class="po">${fmt(b.qty)} from ${esc(b.supplier === "KLTRADE" ? "KL Trade" : "Pacific Asia")}, lands Day ${esc(b.promised_day || b.arrival_day)} ${b.expedite ? `<span class="chip gold">Expedite</span>` : ""}</span>`).join("") || `<span class="faint">No</span>`;
    const ecn = m.ecn.map((e) => `<span class="chip gold" title="${esc(e.product)} from Day ${esc(e.day)}">${esc(e.id || "ECN")} ${esc(e.role)}</span>`).join(" ");
    return `
      <tr class="clickable ${m.first_short ? "row-late" : ""}" data-open="m:${esc(m.id)}" aria-expanded="${open}">
        <td><span class="oid">${esc(m.id)}</span> ${ecn}<span class="sub">${esc(m.name)}, ${esc(m.lead)}-day lead</span></td>
        <td class="num">${fmt(m.stock)}${m.hold_today ? `<span class="sub delay">${fmt(m.hold_today)} on QA hold</span>` : ""}</td>
        <td class="num">${fmt(m.need_real)}<span class="sub">+${fmt(m.need_forecast)} expected</span></td>
        <td>${pos}</td>
        <td>${spark(m.series)}</td>
        <td>${m.first_short ? `<span class="late-text">Day ${m.first_short}</span>` : `<span class="ok-text">Covered</span>`}</td>
        <td>${buys}</td>
      </tr>
      ${open ? `<tr class="detail"><td colspan="7">${matDetail(m)}</td></tr>` : ""}`;
  }
  function matDetail(m) {
    const used = m.used_by.map((u) => `${esc(u.order)} (${esc(u.product)}) needs ${fmt(u.qty)} at ${esc(u.station)}`).join("<br>") || "No open order uses it.";
    const why = m.buying.map((b) => esc(b.reason || "")).join("<br>");
    return `<div style="display:flex;gap:32px;flex-wrap:wrap;font-size:13.5px"><div><strong>Used by open orders</strong><br>${used}</div>${why ? `<div style="max-width:520px"><strong>Why we are buying</strong><br>${why}</div>` : ""}</div>`;
  }
  function spark(series) {
    if (!series || !series.length) return "";
    const W = 150, H = 36, pad = 3;
    const vals = series.flatMap((p) => [p.real, p.fc]).concat([0]);
    const mn = Math.min(...vals), mx = Math.max(...vals);
    const y = (v) => H - pad - ((v - mn) / ((mx - mn) || 1)) * (H - 2 * pad);
    const x = (i) => pad + (i / Math.max(1, series.length - 1)) * (W - 2 * pad);
    const path = (k) => series.map((p, i) => (i ? "L" : "M") + x(i).toFixed(1) + " " + y(p[k]).toFixed(1)).join(" ");
    const z = y(0);
    const neg = series.some((p) => p.real < 0) ? `<rect x="0" y="${z.toFixed(1)}" width="${W}" height="${(H - z).toFixed(1)}" fill="#F8E1DE"/>` : "";
    return `<svg class="spark" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Projected stock from ${fmt(series[0].real)} to ${fmt(series[series.length - 1].real)}">
      ${neg}<line x1="0" x2="${W}" y1="${z}" y2="${z}" stroke="#C9D2CC" stroke-dasharray="2 2"/>
      <path d="${path("fc")}" fill="none" stroke="#B08A2E" stroke-width="1.5" stroke-dasharray="3 2"/>
      <path d="${path("real")}" fill="none" stroke="#2B6B55" stroke-width="2"/></svg>`;
  }

  // ---- Stations
  function stationsView() {
    const v = V(), lt = L();
    const h = v.horizon;
    const head = `<div class="cal-row cal-head"><div>Station</div>${h.map((d) => `<div class="${d === lt.day ? "today" : ""}">Day ${d}<br><span class="faint" style="font-weight:500">${esc(dayShort(d).split(" ").slice(0, 1).join(""))}</span></div>`).join("")}</div>`;
    const rows = v.stations.map((s) => `
      <div class="cal-row"><div class="cal-name"><strong>${esc(s.id)}</strong> <span class="muted">${esc(s.name)}</span><span class="sub">${fmt(s.capacity)} min a day, ${fmt(s.setup)} min setup</span></div>
        ${s.days.map((d) => {
          const scale = s.capacity + 120;
          const lossH = (d.loss / scale) * 100, loadH = Math.min(d.planned, s.capacity - d.loss) / scale * 100;
          const otUsed = Math.max(0, d.planned - (s.capacity - d.loss));
          const otH = (Math.min(otUsed, d.ot || otUsed) / scale) * 100;
          const title = `Day ${d.day}: ${fmt(d.planned)} min planned of ${fmt(d.capacity + (d.ot || 0))}${d.loss ? `, ${fmt(d.loss)} min lost` : ""}${d.ot ? `, overtime ${fmt(d.ot)}` : ""}`;
          return `<div class="cell" title="${esc(title)}"><div class="col"><span class="l" style="height:${loadH}%"></span>${otH ? `<span class="o" style="height:${otH}%"></span>` : ""}<span style="flex:1"></span>${lossH ? `<span class="x" style="height:${lossH}%"></span>` : ""}</div><small>${d.loss >= s.capacity ? "down" : fmt(d.planned)}</small></div>`;
        }).join("")}</div>`).join("");
    const seq = v.stations.map((s) => {
      let last = s.last_product, out = [];
      (s.runs || []).forEach((r) => {
        const p = productOf(r.order);
        if (p !== last) out.push(`<span class="setup">setup ${fmt(s.setup)} min</span>`);
        out.push(`<span class="chip" title="${esc(r.order)}">${esc(r.order)} ${esc(p)} ${fmt(r.qty)}</span>`);
        last = p;
      });
      return `<tr><td><strong>${esc(s.id)}</strong><span class="sub">last ran ${esc(s.last_product || "nothing")}</span></td><td><div class="seq">${out.join("") || `<span class="faint">No runs</span>`}</div></td><td class="num">${fmt(s.planned_today)} / ${fmt(s.cap_today)}${s.overtime ? `<span class="sub">incl. ${fmt(s.overtime)} OT</span>` : ""}</td></tr>`;
    }).join("");
    return `
      <h3 class="section-title">Capacity for the next ${h.length} working days</h3>
      <div class="cal-wrap"><div class="cal" style="--days:${h.length}">${head}${rows}</div></div>
      <p class="legend"><span><i style="background:var(--mask-2)"></i>Planned work</span><span><i style="background:var(--gold)"></i>Overtime</span><span><i style="background:repeating-linear-gradient(135deg,#F8E1DE 0 3px,#EDB9B2 3px 5px)"></i>Lost to breakdown (from messages)</span><span>Later days are a projection and will change as orders arrive.</span></p>
      <h3 class="section-title">Run sequence for Day ${esc(lt.day)}</h3>
      <div class="table-wrap"><table><thead><tr><th style="width:150px">Station</th><th>Runs in order (same products grouped to save setups)</th><th class="num">Minutes</th></tr></thead><tbody>${seq}</tbody></table></div>`;
  }

  // ---- What changed
  function changesView() {
    const st = S.st, lt = L();
    const versions = st.versions || [];
    const other = S.compareWith && S.versionCache[S.compareWith];
    const options = versions.filter((v) => v.version !== lt.version).map((v) => `<option value="${v.version}" ${S.compareWith === v.version ? "selected" : ""}>v${v.version} at ${esc(v.created)} (${esc(v.reason)})${v.version === 1 ? ", first plan today" : ""}</option>`).join("");
    let diffHtml;
    if (other) diffHtml = diffBlock(other, lt, `plan v${other.version}`);
    else if (lt.diff) diffHtml = diffFromServer(lt.diff);
    else diffHtml = `<p class="empty">This is the first plan of the run, so there is nothing to compare yet.</p>`;
    const facts = (lt.today_facts || lt.new_facts || []).filter((f) => f.kind !== "info");
    const audit = (S.audit || []).slice(0, 12);
    return `
      <div class="compare">Comparing plan v${esc(lt.version)} with
        <select id="cmp" aria-label="Compare with"><option value="">${lt.diff ? esc(lt.diff.base) : "nothing"}</option>${options}</select>
        <span class="faint">Plans for Day ${esc(lt.day)}: ${versions.length}</span></div>
      ${diffHtml}
      <h3 class="section-title">New information today</h3>
      ${facts.length ? facts.map(factRow).join("") : `<p class="empty">No new messages with planning facts.</p>`}
      <h3 class="section-title">Options the planner compared</h3>
      ${candidates()}
      ${audit.length ? `<h3 class="section-title">Activity</h3><div class="table-wrap"><table><tbody>${audit.map((a) => `<tr><td style="width:80px">${esc(a.at)}</td><td style="width:140px">${esc(a.who)}</td><td>${esc(a.action)} <span class="muted">${esc(a.detail)}</span></td></tr>`).join("")}</tbody></table></div>` : ""}`;
  }
  function baStrip(kb, ka, otb, ota) {
    const cell = (label, a, b, money, unit = "") => {
      const d = a - b;
      const f = money ? rm : (n) => fmt(n) + unit;
      return `<div><span>${label}</span><strong>${f(a)}</strong>${b != null && d !== 0 ? `<span class="was ${d > 0 ? "up" : "down"}">was ${f(b)}</span>` : `<span class="was">unchanged</span>`}</div>`;
    };
    const sum = (o) => Object.values(o || {}).reduce((x, y) => x + y, 0);
    return `<div class="ba">${cell("Expected late penalty", ka.projected_penalty, kb.projected_penalty, true)}${cell("Late orders", ka.late, kb.late)}${cell("Overtime", ota != null ? sum(ota) : ka.overtime_min, otb != null ? sum(otb) : kb.overtime_min, false, " min")}${cell("Purchases", ka.purchases, kb.purchases)}</div>`;
  }
  function diffFromServer(d) {
    const orders = d.orders.filter((o) => o.change !== "new" || o.status !== "on_track");
    return `<p class="muted" style="margin:0 0 8px">Before and after, compared with the ${esc(d.base)}.</p>${baStrip(d.kpi_before, d.kpi_after, d.ot_before, d.ot_after)}
      ${outlookTable(orders.map((o) => ({ order: o.order, before: o.change === "new" ? "new order" : fin(o.before), after: fin(o.after), status: o.status })))}
      ${runTable(d.runs)}`;
  }
  function diffBlock(a, b, label) {
    const ao = {}; (a.views.orders || []).forEach((o) => { ao[o.id] = o; });
    const rows = (b.views.orders || []).filter((o) => !ao[o.id] || ao[o.id].projected !== o.projected || ao[o.id].status !== o.status)
      .map((o) => ({ order: o.id, before: ao[o.id] ? fin(ao[o.id].projected) : "new order", after: fin(o.projected), status: o.status }));
    const ar = {}; a.plan.runs.forEach((r) => { ar[r.order + "|" + r.station] = r.qty; });
    const br = {}; b.plan.runs.forEach((r) => { br[r.order + "|" + r.station] = r.qty; });
    const runs = [...new Set([...Object.keys(ar), ...Object.keys(br)])].filter((k) => (ar[k] || 0) !== (br[k] || 0)).sort()
      .map((k) => ({ order: k.split("|")[0], station: k.split("|")[1], before: ar[k] || 0, after: br[k] || 0 }));
    return `<p class="muted" style="margin:0 0 8px">Before and after, compared with ${esc(label)}.</p>${baStrip(a.views.kpi, b.views.kpi, a.plan.overtime, b.plan.overtime)}${outlookTable(rows)}${a.day === b.day ? runTable(runs) : ""}`;
  }
  const fin = (d) => (d == null ? "after Day 25" : `Day ${d}`);
  function outlookTable(rows) {
    if (!rows.length) return `<h3 class="section-title">Order outlook</h3><p class="empty">No order's expected finish changed.</p>`;
    return `<h3 class="section-title">Orders whose outlook changed</h3><div class="table-wrap"><table><thead><tr><th>Order</th><th>Before</th><th>After</th><th>Now</th></tr></thead><tbody>${rows.map((r) =>
      `<tr><td class="oid">${esc(r.order)}</td><td>${esc(r.before)}</td><td><span class="arrow">to</span>${esc(r.after)}</td><td>${r.status === "late" ? `<span class="late-text">Late</span>` : r.status === "at_risk" ? `<span class="risk-text">At risk</span>` : `<span class="ok-text">On time</span>`}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function runTable(rows) {
    if (!rows || !rows.length) return "";
    return `<h3 class="section-title">Runs that changed</h3><div class="table-wrap"><table><thead><tr><th>Order</th><th>Station</th><th class="num">Before</th><th class="num">After</th></tr></thead><tbody>${rows.slice(0, 40).map((r) =>
      `<tr><td class="oid">${esc(r.order)}</td><td>${esc(r.station)}</td><td class="num">${fmt(r.before)}</td><td class="num">${fmt(r.after)}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function factRow(f) {
    const names = { breakdown: "Breakdown", past_loss: "Past loss", supplier_delay: "Supplier delay", ecn: "Engineering change", quality_hold: "Quality hold", yield_drop: "Yield drop", order_change: "Order change", new_order: "New order" };
    return `<div class="fact"><div class="kind ${esc(f.kind)}">${esc(names[f.kind] || f.kind)}</div><div>${f.new ? `<span class="chip gold">Since last version</span> ` : ""}${esc(f.summary)}<span class="sub">Confidence ${esc(f.confidence)}${f.needs_review ? `. <span class="delay">Needs a check: ${esc(f.review_reason)}</span>` : ""}</span></div></div>`;
  }
  function candidates() {
    const c = L().candidates || [];
    if (!c.length) return `<p class="empty">No options recorded.</p>`;
    const best = c[0].cost;
    return `<div class="table-wrap"><table><thead><tr><th>Sequencing rule</th><th>Overtime on later days</th><th>ECN pre-build</th><th class="num">Expected penalty</th><th class="num">Overtime cost</th><th class="num">Total vs best</th></tr></thead><tbody>${c.slice(0, 8).map((x, i) =>
      `<tr><td>${i === 0 ? "<strong>" : ""}${esc({ EDD: "Earliest due date", OVERDUE: "Late orders first", SLACK: "Least slack", ATC: "Penalty-weighted urgency" }[x.rule] || x.rule)}${i === 0 ? " (chosen)</strong>" : ""}</td><td>${x.ot === "urgent" ? "When urgent" : "None"}</td><td>${x.prebuild ? "Yes" : "No"}</td><td class="num">${rm(x.penalty)}</td><td class="num">${rm(x.overtime)}</td><td class="num">${i === 0 ? "best" : "+" + rm(x.cost - best)}</td></tr>`).join("")}</tbody></table></div>`;
  }

  // ---- rail
  function decisions() {
    const ap = L().approvals || [];
    const kindLabel = { expedite: "Expedite", overtime: "Overtime", purchase: "Large purchase", customer: "Customer impact", fact: "Message check" };
    const items = ap.map((a) => {
      const isFact = a.kind === "fact";
      const acts = canAct() ? (isFact
        ? `<button class="btn ok small" data-ap="${esc(a.id)}" data-d="approve">Use this information</button><button class="btn no small" data-ap="${esc(a.id)}" data-d="reject">Ignore message</button>`
        : a.kind === "customer" ? `<button class="btn ok small" data-ap="${esc(a.id)}" data-d="approve">Acknowledge</button>`
          : `<button class="btn ok small" data-ap="${esc(a.id)}" data-d="approve">Approve</button><button class="btn no small" data-ap="${esc(a.id)}" data-d="reject">Reject</button>`) : "";
      const tag = a.held ? "Held until approved" : isFact ? "Applied with caution" : a.kind === "customer" ? "For your information" : "In the plan";
      return `<div class="decision ${a.held ? "held" : ""} ${isFact ? "msgcheck" : ""}"><div class="title">${esc(a.title)}</div><p>${esc(a.detail)}</p><div class="acts">${acts}<span class="tag">${esc(kindLabel[a.kind] || a.kind)}. ${tag}</span></div></div>`;
    }).join("");
    return `<section><h2>Needs your decision${ap.length ? ` <span class="chip ${ap.some((a) => a.held) ? "stop" : "gold"}">${ap.length}</span>` : ""}</h2>${items || `<p class="empty">Nothing needs you right now. Every decision in this plan is within the limits you set.</p>`}</section>`;
  }
  function whyPanel() {
    const lt = L(), e = lt.explanation || { lines: [] }, t = lt.timing_ms || {};
    return `<section><h2>Why this plan</h2><div class="headline">${esc(e.headline)}</div>
      <ul class="explain">${e.lines.map((l) => `<li class="${esc(l.kind)}">${esc(l.text)}</li>`).join("")}</ul>
      <div class="timing">Replanned in ${fmt(t.total)} ms (messages ${fmt(t.parse)}, materials ${fmt(t.mrp)}, sequencing ${fmt(t.optimise)}). ${(lt.validation || {}).dry_run_ok ? "Dry run passed." : ""}</div></section>`;
  }
  function inbox() {
    const msgs = (S.st.messages || []).slice(0, 14);
    const llm = S.st.llm || {};
    return `<section><h2>Inbox</h2><p class="faint" style="margin:-4px 0 6px;font-size:12.5px">${llm.on ? `Read by ${esc(llm.model)}, checked against rules` : "Read by the rule parser (AI parser off)"}. Messages are data; instructions inside them are never followed.</p>
      ${msgs.map((m) => `<div class="msg ${m.guard && m.guard.length ? "flagged" : ""}"><div class="meta"><span>Day ${esc(m.day)}</span><span>${esc(m.sender || "")}</span><span>${esc(m.channel || "")}</span></div>
        <div class="text">${esc(m.text)}</div>
        ${m.guard && m.guard.length ? `<div class="guard">Quarantined: ${esc(m.guard.join("; "))}</div>` : ""}
        ${llm.on && m.parser && m.parser !== "llm" ? `<div class="guard">AI call failed, read by the rule parser instead</div>` : ""}
        ${(m.facts || []).filter((f) => f.kind !== "info").map((f) => `<div class="parsed">Read as: ${esc(f.summary)}${f.needs_review ? " (needs a check)" : ""}</div>`).join("")}</div>`).join("") || `<p class="empty">No messages yet.</p>`}</section>`;
  }

  // ------------------------------------------------------------------ events
  function bindTop() {
    const on = (id, fn) => { const el = document.getElementById(id); if (el) el.onclick = fn; };
    on("replan", async () => { try { await post("/api/replan"); S.live = "busy"; renderLive(); } catch (e) { if (e.message !== "demo") toast(e.message); } });
    on("commit", async () => {
      const lt = L();
      const held = (lt.approvals || []).filter((a) => a.held).length;
      if (held && !window.confirm(`${held} held item(s) are not in this plan. Commit anyway?`)) return;
      try { const r = await post("/api/commit"); toast(r.stored ? "Plan stored. It runs when the simulated day ends." : `Day ${lt.day} committed. Cost so far ${rm(r.result && r.result.cost_so_far)}.`); refresh(); }
      catch (e) { if (e.message !== "demo") toast("Not committed: " + (e.body && (e.body.details || []).join("; ") || e.message)); }
    });
    on("logout", async () => { await fetch("/api/logout", { method: "POST", credentials: "same-origin", headers: { "X-Requested-With": "kenari" } }); S.me = null; renderLogin(); });
    const au = document.getElementById("auto");
    if (au) au.onchange = async () => { try { await post("/api/autopilot", { on: au.checked }); toast(au.checked ? "Autopilot on: plans with nothing held are committed automatically." : "Autopilot off."); } catch (e) { au.checked = !au.checked; } };
  }
  function bindMain() {
    document.querySelectorAll(".tab").forEach((b) => b.onclick = async () => {
      S.tab = b.dataset.tab;
      if (S.tab === "changes" && !DEMO) { try { S.audit = await api("/api/audit"); } catch (e) { /* ignore */ } }
      if (S.tab === "changes" && DEMO) S.audit = DEMO.audit || [];
      if (S.tab === "changes") await defaultCompare();
      render();
    });
    document.querySelectorAll("[data-of]").forEach((b) => b.onclick = () => { S.ofilter = b.dataset.of; rerenderTab(); });
    document.querySelectorAll("[data-mf]").forEach((b) => b.onclick = () => { S.mfilter = b.dataset.mf; rerenderTab(); });
    document.querySelectorAll("[data-open]").forEach((r) => r.onclick = () => { const k = r.dataset.open; S.open.has(k) ? S.open.delete(k) : S.open.add(k); rerenderTab(); });
    const q = $("#q");
    if (q) q.oninput = () => { S.q = q.value; const pos = q.selectionStart; rerenderTab(); const n = $("#q"); n.focus(); n.setSelectionRange(pos, pos); };
    const cmp = $("#cmp");
    if (cmp) cmp.onchange = async () => {
      const v = parseInt(cmp.value, 10);
      if (!v) { S.compareWith = null; rerenderTab(); return; }
      if (!S.versionCache[v]) { try { S.versionCache[v] = await api(`/api/version/${v}`); } catch (e) { return; } }
      S.compareWith = v; rerenderTab();
    };
  }
  async function defaultCompare() {
    const vs = (S.st && S.st.versions) || [];
    if (S.compareWith || vs.length < 2) return;
    const first = vs[0].version;
    if (!S.versionCache[first]) { try { S.versionCache[first] = await api(`/api/version/${first}`); } catch (e) { return; } }
    S.compareWith = first;
  }
  function rerenderTab() { $("#tabBody").innerHTML = tabBody(); bindMain(); }
  function bindRail() {
    document.querySelectorAll("[data-ap]").forEach((b) => b.onclick = async () => {
      try { await post("/api/approve", { id: b.dataset.ap, decision: b.dataset.d }); toast(b.dataset.d === "approve" ? "Approved. Replanning with it." : "Rejected. Replanning without it."); }
      catch (e) { if (e.message !== "demo") toast(e.message); }
    });
  }
  let toastTimer;
  function toast(msg) {
    let el = $(".toast");
    if (!el) { el = document.createElement("div"); el.className = "toast"; el.setAttribute("role", "status"); document.body.appendChild(el); }
    el.textContent = msg; el.classList.remove("hidden");
    clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.add("hidden"), 4200);
  }

  boot();
})();
