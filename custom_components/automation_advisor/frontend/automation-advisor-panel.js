// Jarvis sidebar panel. Plain ES web component, zero build step, zero external dependencies.

const CATEGORY = {
  trigger_action: "Reacts to a sensor",
  auto_off: "Auto off",
  routine: "Daily routine",
  overridden: "You keep undoing it",
  broken: "Broken automation",
  stuck_on: "Stays on too long",
  ai: "AI idea (checked)",
};

const READONLY_LABEL = {
  accept: "Get YAML to add",
  modify: "Get changed YAML",
  delete: "I'll delete it",
  disable: "I'll turn it off",
};

const ACTION_LABEL = {
  accept: "Create & enable",
  modify: "Apply change",
  delete: "Delete automation",
  disable: "Turn off",
};

const FEEDBACK_REASON_LABEL = {
  too_aggressive: "Too aggressive",
  wrong_time: "Wrong time",
  keep_manual: "Keep manual",
  already_handled: "Already handled",
  helpful: "Helpful",
  other: "Other",
};

const NEGATIVE_REASONS = [
  ["too_aggressive", "Too aggressive"],
  ["wrong_time", "Wrong time"],
  ["keep_manual", "Keep manual"],
  ["already_handled", "Already handled"],
];

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  })[c]);
}

function ago(ts) {
  if (!ts) return "never";
  const s = Date.now() / 1000 - ts;
  if (s < 0) {
    const m = Math.round(-s / 60);
    if (m < 90) return `in ${m} min`;
    return m < 2880 ? `in ${Math.round(m / 60)} h` : `in ${Math.round(m / 1440)} days`;
  }
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 129600) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

class AutomationAdvisorPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._tab = "pending";
    this._data = null;
    this._busy = {};
    this._error = null;
    this._open = {};
    this._editing = {};
    this._drafts = {};
    this._asks = {};
    this._editErr = {};
    this._filter = { query: "", category: "" };
    this._negOpen = {};
    this._fbBusy = {};
    this._fbErr = {};
    this._copied = {};
    this._testBusy = false;
    this._testResult = null;
    this._cancelling = false;
    this._fix = { open: false, list: null, automation: "", problem: "", busy: false, error: null, done: null };
    this._applyAsk = {};
    this._build = { open: false, devices: null, device: "", request: "", busy: false, error: null, notes: null };
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) {
      this._load();
      this._subscribe();
    }
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.hass = hass;
  }

  set narrow(v) {
    this._narrow = v;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.narrow = v;
  }

  disconnectedCallback() {
    if (this._unsub) this._unsub.then((u) => u()).catch(() => {});
    if (this._unsubLive) this._unsubLive.then((u) => u()).catch(() => {});
    clearInterval(this._tick);
    this._unsub = null;
    this._unsubLive = null;
  }

  connectedCallback() {
    if (this._hass && !this._unsub) this._subscribe();
    this._render();
  }

  _aiConfigured(d = this._data) {
    if (!d) return false;
    if (d.provider && typeof d.provider.configured === "boolean") {
      return d.provider.configured;
    }
    return Boolean(d.ai_entity);
  }

  _subscribe() {
    this._unsub = this._hass.connection.subscribeMessage(() => this._load(), { type: "automation_advisor/subscribe" });
    this._unsubLive = this._hass.connection.subscribeMessage((ev) => {
      const was = !!this._live;
      this._live = ev.live;
      if (!this._live) this._cancelling = false;
      if (!!this._live !== was) this._render(); else this._renderLive();
    }, { type: "automation_advisor/live" });
    clearInterval(this._tick);
    this._tick = setInterval(() => { if (this._live) this._renderLive(); }, 1000);
  }

  _renderLive() {
    const box = this.shadowRoot.getElementById("live");
    if (!box) return;
    const l = this._live;
    if (!l) { box.innerHTML = ""; return; }
    const secs = (t) => Math.max(0, Math.round(Date.now() / 1000 - t));
    const fmt = (n) => (n >= 60 ? `${Math.floor(n / 60)}m ${n % 60}s` : `${n}s`);
    const done = (l.done || []).map((d) => `<li class="ok">✓ ${esc(d.step)} <span class="small">${fmt(d.seconds)}</span></li>`).join("");
    const cur = l.step ? `<li class="cur"><span class="spin"></span> ${esc(l.step)} <span class="small">${fmt(secs(l.step_started))}</span></li>` : "";
    const stream = (label, text, n) => text ? `<p class="small"><b>${label}</b> (${n || text.length} characters so far)</p><pre class="stream" data-k="${label}">${esc(text)}</pre>` : "";
    const keep = {};
    box.querySelectorAll("pre.stream").forEach((p) => { keep[p.dataset.k] = p.scrollHeight - p.scrollTop - p.clientHeight < 30; });
    const canCancel = l.kind === "run";
    box.innerHTML = `<div class="live" aria-live="polite">
      <div class="live-head">
        <div><b>Jarvis is analysing…</b> <span class="small">${fmt(secs(l.started))} so far</span></div>
        ${canCancel ? `<button class="ghost danger-text" id="cancel-run" ${this._cancelling ? "disabled" : ""}>${this._cancelling ? "Cancelling…" : "Cancel"}</button>` : ""}
      </div>
      <ul class="steps">${done}${cur}</ul>
      ${stream("Model thinking", l.thinking, l.thinking_chars)}
      ${stream("Model writing", l.answer, l.answer_chars)}
      ${l.step && l.step.startsWith("Asking") && !l.thinking && !l.answer ? `<p class="small">Waiting for the model to start (loading into memory can take ~20 s)…</p>` : ""}
    </div>`;
    box.querySelectorAll("pre.stream").forEach((p) => { if (keep[p.dataset.k] !== false) p.scrollTop = p.scrollHeight; });
    box.querySelector("#cancel-run")?.addEventListener("click", () => this._cancelRun());
  }

  async _load(force = false) {
    this._forceNext = force;
    try {
      this._data = await this._hass.callWS({ type: "automation_advisor/list" });
      this._error = null;
    } catch (e) {
      this._error = e.message || String(e);
    }
    this._render();
  }

  async _decide(id, action) {
    if (action === "delete" && !confirm("Delete this automation? A copy is kept with this suggestion.")) return;
    if (action === "rollback" && !confirm("Roll back this change? Jarvis will revert what it applied and avoid repeating the same suggestion.")) return;
    this._busy[id] = action;
    this._render();
    try {
      await this._hass.callWS({ type: "automation_advisor/decide", suggestion_id: id, action });
      this._error = null;
    } catch (e) {
      this._error = e.message || String(e);
    }
    delete this._busy[id];
    await this._load();
  }

  async _feedback(id, rating, reason = null) {
    this._fbBusy[id] = rating;
    this._fbErr[id] = null;
    this._renderCards();
    try {
      const payload = { type: "automation_advisor/feedback", suggestion_id: id, rating };
      if (reason) payload.reason = reason;
      await this._hass.callWS(payload);
      delete this._negOpen[id];
    } catch (e) {
      this._fbErr[id] = e.message || String(e);
    }
    delete this._fbBusy[id];
    await this._load();
  }

  async _testProvider() {
    this._testBusy = true;
    this._testResult = null;
    this._render();
    try {
      this._testResult = await this._hass.callWS({ type: "automation_advisor/test_provider" });
    } catch (e) {
      this._testResult = { ok: false, error: e.message || String(e) };
    }
    this._testBusy = false;
    this._render();
  }

  async _cancelRun() {
    if (this._cancelling) return;
    this._cancelling = true;
    this._renderLive();
    try {
      await this._hass.callWS({ type: "automation_advisor/cancel" });
    } catch (e) {
      this._error = `Cancel failed: ${e.message || String(e)}`;
      this._cancelling = false;
      this._render();
    }
  }

  async _run() {
    this._busy.__run = true;
    this._cancelling = false;
    this._render();
    this._result = null;
    try {
      const res = await this._hass.callWS({ type: "automation_advisor/run" });
      this._error = null;
      this._result = res.skipped ? { skipped: true } : res.cancelled ? { cancelled: true } : res.report || {};
      this._tab = "pending";
    } catch (e) {
      this._error = `Analysis failed: ${e.message || String(e)}`;
    }
    delete this._busy.__run;
    this._cancelling = false;
    await this._load();
  }

  _buildBox() {
    const b = this._build;
    const notes = b.notes ? `<div class="result"><button class="close" id="build-notes-close" aria-label="Close notes">✕</button><p><b>Notes from Jarvis:</b> ${esc(b.notes)}</p></div>` : "";
    if (!b.open) {
      return `${notes}<div class="fixbar"><button class="link" id="build-open">Set something up with Jarvis (e.g. a new remote or sensor)</button></div>`;
    }
    const opts = (b.devices || []).map((d) => `<option value="${esc(d.id)}" ${d.id === b.device ? "selected" : ""}>${esc(d.name)}${d.area ? ` — ${esc(d.area)}` : ""}${d.model ? ` (${esc(d.model)})` : ""}</option>`).join("");
    return `${notes}<div class="card fixcard">
      <h3>Set something up with Jarvis</h3>
      <p class="small">Say what you want. If it is about one device (a new remote, sensor or plug), pick it so Jarvis sees its exact buttons and events. You review, edit and approve before anything changes.</p>
      ${b.devices === null ? `<p class="small">Loading your devices…</p>` : `
      <select id="build-device"><option value="">No specific device</option>${opts}</select>
      <textarea id="build-request" class="problem" placeholder="e.g. Use my new IKEA 4-button remote for the bedroom: up = lights on, down = off, left/right = dimmer/brighter.">${esc(b.request)}</textarea>
      <div class="actions">
        <button class="primary" id="build-go" ${b.busy || !b.request.trim() ? "disabled" : ""}>${b.busy ? "Jarvis is setting it up… (1–3 min)" : "Set it up"}</button>
        <button class="ghost" id="build-close" ${b.busy ? "disabled" : ""}>Close</button>
      </div>`}
      ${b.error ? `<div class="error">${esc(b.error)}</div>` : ""}
    </div>`;
  }

  async _askBuild() {
    const b = this._build;
    b.busy = true; b.error = null; b.notes = null;
    this._render(true);
    try {
      const res = await this._hass.callWS({ type: "automation_advisor/build", request: b.request.trim(), device_id: b.device || null });
      this._highlight = res.suggestions[0]?.id;
      this._tab = "pending";
      this._build = { open: false, devices: b.devices, device: "", request: "", busy: false, error: null,
        notes: [res.notes, ...(res.problems || []).map((p) => `Not shown: ${p}`)].filter(Boolean).join(" ") || null };
    } catch (e) {
      b.error = e.message || String(e);
      b.busy = false;
    }
    await this._load(true);
  }

  _fixBox() {
    const f = this._fix;
    if (!f.open) {
      return `<div class="fixbar"><button class="link" id="fix-open">Ask Jarvis about an automation that doesn't work right</button></div>`;
    }
    const opts = (f.list || []).map((a) => `<option value="${esc(a.entity_id)}" ${a.entity_id === f.automation ? "selected" : ""}>${esc(a.alias)}${a.enabled ? "" : " (off)"}</option>`).join("");
    return `<div class="card fixcard">
      <h3>Ask Jarvis to fix an automation</h3>
      <p class="small">Pick the automation and say what goes wrong. Jarvis checks the automation, its traces and recent device activity, then proposes a fix with a replay on your history.</p>
      ${f.list === null ? `<p class="small">Loading your automations…</p>` : `
      <select id="fix-auto"><option value="">Choose an automation…</option>${opts}</select>
      <textarea id="fix-problem" class="problem" placeholder="e.g. The basement lights stay on for hours after everyone has left. / It turns the light on during the day. / It never runs.">${esc(f.problem)}</textarea>
      <div class="actions">
        <button class="primary" id="fix-go" ${f.busy || !f.automation || !f.problem.trim() ? "disabled" : ""}>${f.busy ? "Jarvis is looking at it… (1–3 min)" : "Ask Jarvis for a fix"}</button>
        <button class="ghost" id="fix-close" ${f.busy ? "disabled" : ""}>Close</button>
      </div>`}
      ${f.error ? `<div class="error">${esc(f.error)}</div>` : ""}
    </div>`;
  }

  async _askFix(entityId, problem, applyId) {
    const target = applyId ? this._applyAsk[applyId] : this._fix;
    target.busy = true; target.error = null;
    this._render(true);
    try {
      const rec = await this._hass.callWS({ type: "automation_advisor/fix", automation: entityId, problem });
      this._highlight = rec.id;
      this._tab = "pending";
      if (applyId) delete this._applyAsk[applyId];
      else this._fix = { open: false, list: this._fix.list, automation: "", problem: "", busy: false, error: null };
    } catch (e) {
      target.error = e.message || String(e);
      target.busy = false;
    }
    await this._load(true);
  }

  _applyFix(rec) {
    const r = rec.result || {};
    if (rec.status !== "accepted" || !r.entity_id || r.deleted || !this._aiConfigured()) return "";
    const st = this._applyAsk[rec.id] || { text: "", busy: false, error: null };
    this._applyAsk[rec.id] = st;
    return `<div class="ask applyask">
      <input type="text" data-applyask="${esc(rec.id)}" placeholder="Not working as expected? Tell Jarvis what's wrong" value="${esc(st.text)}">
      <button class="primary" data-applygo="${esc(rec.id)}" data-entity="${esc(r.entity_id)}" ${st.busy ? "disabled" : ""}>${st.busy ? "Jarvis is looking at it…" : "Ask Jarvis for a fix"}</button>
    </div>${st.error ? `<div class="error">${esc(st.error)}</div>` : ""}`;
  }

  _edited(s) {
    const e = (s.evidence?.edits || []).slice(-1)[0];
    if (!e) return "";
    return `<p class="small edited">${e.how === "yaml" ? "Edited by you (YAML)." : `Changed by Jarvis as you asked: “${esc(e.instruction)}”.`} The replay below is for this version.</p>`;
  }

  _editors(rec) {
    const s = rec.suggestion;
    if (!s.automation) return "";
    const id = esc(rec.id);
    const mode = this._editing[rec.id];
    const busy = this._busy[rec.id];
    const editable = rec.status !== "accepted";
    const copiedLabel = this._copied[rec.id] === "yaml" ? "Copied" : "Copy YAML";
    let out = `<div class="edit-row">
      <button class="link" data-edit="${id}" data-mode="yaml">${mode === "yaml" ? "Close YAML" : editable ? "Edit YAML" : "Show YAML"}</button>
      ${editable ? `<button class="link" data-edit="${id}" data-mode="ai">${mode === "ai" ? "Close" : "Change with Jarvis"}</button>` : ""}
      ${rec.yaml ? `<button class="link" data-copy="${id}" data-copy-kind="yaml">${copiedLabel}</button>` : ""}
    </div>`;
    if (mode === "yaml") {
      const draft = this._drafts[rec.id] ?? rec.yaml ?? "";
      out += `<textarea class="yaml" data-draft="${id}" spellcheck="false" ${editable ? "" : "readonly"}>${esc(draft)}</textarea>`;
      if (editable) out += `<div class="actions"><button class="primary" data-save="${id}" ${busy ? "disabled" : ""}>${busy === "save" ? "Checking and replaying…" : "Save and re-check"}</button>
        <button class="ghost" data-reset="${id}">Undo my changes</button></div>`;
    }
    if (mode === "ai") {
      out += `<div class="ask"><input type="text" data-ask="${id}" placeholder="e.g. only after 10 pm · also turn on the strip · wait 15 minutes instead"
        value="${esc(this._asks[rec.id] || "")}">
        <button class="primary" data-ask-go="${id}" ${busy ? "disabled" : ""}>${busy === "ask" ? "Jarvis is editing… (up to a minute)" : "Ask Jarvis"}</button></div>`;
    }
    if (this._editErr[rec.id]) out += `<div class="error">${esc(this._editErr[rec.id])}</div>`;
    return out;
  }

  async _edit(id, payload, kind) {
    this._busy[id] = kind;
    this._editErr[id] = null;
    this._render(true);
    try {
      await this._hass.callWS({ type: "automation_advisor/edit", suggestion_id: id, ...payload });
      delete this._drafts[id];
      delete this._asks[id];
      this._editing[id] = null;
    } catch (e) {
      this._editErr[id] = e.message || String(e);
    }
    delete this._busy[id];
    await this._load(true);
  }

  _chipKey(s) {
    if (s.category !== "ai") return s.category;
    if (s.evidence?.built) return "ai_built";
    const k = s.evidence?.ai_kind;
    return k === "modify" ? "ai_modify" : (k === "delete" || k === "disable") ? "ai_remove" : "ai_create";
  }

  _chip(s) {
    if (s.category !== "ai") return CATEGORY[s.category] || s.category;
    if (s.evidence?.built) return "Jarvis: set up on request";
    const k = s.evidence?.ai_kind;
    return k === "modify" ? "Jarvis: fix an automation" : k === "delete" || k === "disable" ? "Jarvis: remove an automation" : "Jarvis: new automation";
  }

  _confBadge(s) {
    const pct = Math.round((s.confidence || 0) * 100);
    const tier = pct >= 80 ? "High" : pct >= 60 ? "Medium" : "Low";
    const bt = s.evidence?.backtest;
    const parts = [`${tier} confidence (${pct}%)`];
    if (bt && bt.supported !== false) {
      if (bt.actions != null) parts.push(`${bt.actions} replay event(s)`);
      if (bt.good_rate != null) parts.push(`${Math.round(bt.good_rate * 100)}% good`);
      if (bt.unwanted_pct != null) parts.push(`${bt.unwanted_pct}% unwanted`);
    }
    const tip = parts.join(" · ");
    return `<span class="conf" title="${esc(tip)}"><span style="width:${pct}%"></span></span>
      <span class="pct" title="${esc(tip)}">${tier} · ${pct}%</span>`;
  }

  _healthPill(rec) {
    if (rec.status !== "accepted") return "";
    const o = rec.outcome;
    if (!o) {
      if (rec.result?.manual) return `<span class="health monitoring">Manual YAML</span>`;
      return "";
    }
    const runsTxt = o.runs ? ` · ${o.runs} run${o.runs === 1 ? "" : "s"}` : "";
    let cls = "monitoring";
    let text = `Monitoring${runsTxt}`;
    if (o.health === "healthy") {
      cls = "ok";
      text = `Healthy · ${o.kept_pct}% kept${runsTxt}`;
    } else if (o.health === "needs_attention") {
      cls = "bad";
      text = `Needs attention · ${o.kept_pct}% kept${runsTxt}`;
    } else if (o.health === "disabled") {
      cls = "warn";
      text = "Disabled";
    } else if (o.health === "removed") {
      cls = "warn";
      text = "Removed";
    }
    const ext = o.external_change ? ` <span class="small muted">(edited outside Jarvis)</span>` : "";
    return `<span class="health ${cls}" title="Post-apply health evaluated ${ago(o.evaluated_at)}">${esc(text)}</span>${ext}`;
  }

  _feedbackBar(rec) {
    const id = esc(rec.id);
    const fb = rec.feedback;
    const busy = this._fbBusy[rec.id];
    const negOpen = Boolean(this._negOpen[rec.id]);
    const posActive = fb?.rating === "positive";
    const negActive = fb?.rating === "negative";
    const reasonText = fb?.reason ? ` (${FEEDBACK_REASON_LABEL[fb.reason] || fb.reason})` : "";
    const statusTxt = fb ? `<span class="small fb-status">${posActive ? "Marked helpful" : `Noted${reasonText}`}</span>` : "";
    const chips = negOpen ? `<div class="fb-reasons">
      <span class="small">Why? (optional):</span>
      ${NEGATIVE_REASONS.map(([code, label]) =>
        `<button class="chip-btn" data-fb-id="${id}" data-fb-rating="negative" data-fb-reason="${code}" ${busy ? "disabled" : ""}>${esc(label)}</button>`
      ).join("")}
      <button class="chip-btn" data-fb-id="${id}" data-fb-rating="negative" ${busy ? "disabled" : ""}>Just thumbs down</button>
    </div>` : "";
    const err = this._fbErr[rec.id] ? `<div class="error">${esc(this._fbErr[rec.id])}</div>` : "";
    return `<div class="fb-row">
      <button class="icon-btn ${posActive ? "on-pos" : ""}" data-fb-id="${id}" data-fb-rating="positive" data-fb-reason="helpful" title="Thumbs up (helpful)" aria-label="Thumbs up" ${busy ? "disabled" : ""}>👍</button>
      <button class="icon-btn ${negActive || negOpen ? "on-neg" : ""}" data-fb-neg-toggle="${id}" title="Thumbs down (give feedback)" aria-label="Thumbs down" aria-expanded="${negOpen ? "true" : "false"}" ${busy ? "disabled" : ""}>👎</button>
      ${statusTxt}
    </div>${chips}${err}`;
  }

  _replay(bt, label) {
    if (!bt) return "";
    if (label === "Today") {
      return `<div class="replay warn"><b>Today.</b> ${esc(bt.summary)}${bt.examples?.length ? `<br><span class="small">e.g. ${esc(bt.examples[0])}</span>` : ""}</div>`;
    }
    const cls = !bt.supported ? "warn" : bt.passes ? "ok" : bt.unwanted_pct > 25 ? "bad" : "warn";
    const badge = label ? label : !bt.supported ? "Not replayed" : bt.passes ? "Checked on your history" : "Weak on your history";
    return `<div class="replay ${cls}"><b>${badge}.</b> ${esc(bt.summary)}${
      bt.examples?.length && !bt.passes ? `<br><span class="small">e.g. ${esc(bt.examples[0])}</span>` : ""}</div>`;
  }

  _replaySection(s) {
    const before = s.evidence?.backtest_before;
    const after = s.evidence?.backtest;
    if (before && after) {
      return `<div class="replay-compare">${this._replay(before, "Today")}${this._replay(after, "With this change")}</div>`;
    }
    return `${before ? this._replay(before, "Today") : ""}${this._replay(after, before ? "With this change" : null)}`;
  }

  _report(rep, fresh) {
    if (!rep) return "";
    if (rep.skipped) return `<div class="result">An analysis is already running; results appear here when it finishes.</div>`;
    if (rep.cancelled) return `<div class="result">${fresh ? `<button class="close" id="close-result" aria-label="Close">✕</button>` : ""}<p><b>Analysis cancelled.</b> ${esc(rep.headline || "Stopped before finishing.")}</p></div>`;
    const lead = fresh
      ? (rep.new ? `<b>${rep.new} new suggestion${rep.new === 1 ? "" : "s"}</b> below.` : "<b>No new suggestions.</b>")
      : "Last analysis:";
    const health = (rep.automations || []).map((h) =>
      `<li>${esc(h.alias)}: ran ${h.runs}×, kept ${h.kept_pct}%${h.undone ? ` (undone ${h.undone}×)` : ""}</li>`).join("");
    const near = (rep.near_misses || []).map((n) => `<li>${esc(n)}</li>`).join("");
    const ai = rep.ai;
    const aiLine = !ai ? "" : ai.error
      ? `<p class="small bad">AI step failed (${esc(ai.entity)}): ${esc(ai.error)}.</p>`
      : `<p class="small">AI (${esc(ai.entity)}) got ${rep.leads ?? 0} lead(s) from the statistics, proposed ${ai.proposed} item(s)${ai.revised ? `, revised ${ai.revised}` : ""}; ${ai.accepted.length} held up on your history.</p>`;
    const aiRejected = (ai?.rejected || []).map((r) => `<li>${esc(r.title)}: ${esc(r.reason)}</li>`).join("");
    const open = this._open.__report;
    return `
      <div class="result">
        ${fresh ? `<button class="close" id="close-result" aria-label="Close">✕</button>` : ""}
        <p>${lead} ${esc(rep.headline || "")}</p>
        <p class="small">Looked at ${rep.events ?? 0} events over ${rep.days ?? 0} day(s): ${rep.targets ?? 0} lights/switches, ${rep.sensors ?? 0} sensors,
          ${rep.manual_actions ?? 0} changes by hand, ${rep.automated_actions ?? 0} by automations.${fresh && rep.pending != null ? ` ${rep.pending} suggestion(s) waiting for you.` : ""}</p>
        ${aiLine}
        ${health || near || aiRejected ? `<button class="link" id="toggle-report">${open ? "Hide" : "Show"} details</button>` : ""}
        ${open && health ? `<p class="small"><b>Your automations</b></p><ul class="small">${health}</ul>` : ""}
        ${open && near ? `<p class="small"><b>Closest to a suggestion</b></p><ul class="small">${near}</ul>` : ""}
        ${open && aiRejected ? `<p class="small"><b>AI ideas that were not shown</b></p><ul class="small">${aiRejected}</ul>` : ""}
      </div>`;
  }

  async _clear() {
    if (!confirm("Remove all suggestions, including dismissed and applied ones? Automations you already created stay.")) return;
    try {
      await this._hass.callWS({ type: "automation_advisor/clear" });
      this._result = null;
      this._error = null;
    } catch (e) {
      this._error = e.message || String(e);
    }
    await this._load();
  }

  _items(status) {
    return (this._data?.suggestions || []).filter((s) => s.status === status);
  }

  _filteredItems(status) {
    const items = this._items(status);
    const q = (this._filter.query || "").trim().toLowerCase();
    const cat = this._filter.category || "";
    if (!q && !cat) return items;
    return items.filter((rec) => {
      const s = rec.suggestion || {};
      if (cat && this._chipKey(s) !== cat) return false;
      if (!q) return true;
      const hay = [
        s.title,
        s.description,
        s.target_automation,
        s.evidence?.does,
        s.evidence?.exactly,
        s.evidence?.asked,
        s.evidence?.device,
        rec.result?.entity_id,
      ].filter(Boolean).join(" ").toLowerCase();
      return hay.includes(q);
    });
  }

  _card(rec) {
    const s = rec.suggestion;
    const busy = this._busy[rec.id];
    let buttons = "";
    if (rec.status === "pending" || rec.status === "dismissed") {
      const ro = this._data?.source && !this._data.source.can_write;
      const label = (o) => (ro ? READONLY_LABEL[o] : ACTION_LABEL[o]) || o;
      buttons = s.options.map((o, i) =>
        `<button class="${i === 0 ? "primary" : ""} ${o === "delete" ? "danger" : ""}" data-id="${esc(rec.id)}" data-action="${o}" ${busy ? "disabled" : ""}>${busy === o ? "Working…" : label(o)}</button>`
      ).join("");
      buttons += rec.status === "pending"
        ? `<button class="ghost" data-id="${esc(rec.id)}" data-action="dismiss" ${busy ? "disabled" : ""}>Dismiss</button>`
        : `<button class="ghost" data-id="${esc(rec.id)}" data-action="restore" ${busy ? "disabled" : ""}>Move back to suggestions</button>`;
    } else if (rec.status === "accepted") {
      const r = rec.result || {};
      const canRollback = Boolean(r && !r.manual && !r.rolled_back && (!this._data?.source || this._data.source.can_write));
      if (canRollback) {
        buttons = `<button class="danger" data-id="${esc(rec.id)}" data-action="rollback" ${busy ? "disabled" : ""}>${busy === "rollback" ? "Rolling back…" : "Rollback"}</button>`;
      }
    }

    let meta = "";
    let historyHtml = "";
    if (rec.status === "dismissed") {
      meta = rec.rolled_back_at
        ? `Rolled back ${ago(rec.rolled_back_at)} · removed ${ago(rec.expires)}`
        : `Dismissed ${ago(rec.dismissed_at)} · removed ${ago(rec.expires)}`;
    }
    if (rec.status === "accepted") {
      const r = rec.result || {};
      const what = r.deleted ? "deleted" : r.modified ? "changed" : r.disabled ? "turned off" : "created";
      const hist = rec.history || [];
      meta = r.manual
        ? `Handed to you ${ago(rec.decided_at)}`
        : `${what[0].toUpperCase() + what.slice(1)} ${ago(rec.decided_at)}` +
          (r.entity_id && !r.deleted ? ` · <a href="/config/automation/dashboard">${esc(r.entity_id)}</a>` : "");
      if (hist.length) {
        const items = hist.slice().reverse().slice(0, 5).map((h) =>
          `<li>${esc(h.action || "updated")} ${ago(h.at)}${h.asked ? ` — “${esc(h.asked)}”` : ""}</li>`
        ).join("");
        historyHtml = `<details class="hist-details"><summary class="small">Edit &amp; fix history (${hist.length})</summary><ul class="small hist-list">${items}</ul></details>`;
      }
    }

    const manualCopyLabel = this._copied[rec.id] === "manual" ? "Copied" : "Copy YAML";

    return `
      <div class="card ${this._highlight === rec.id ? "highlight" : ""}">
        <div class="head">
          <span class="chip ${s.kind}">${esc(this._chip(s))}</span>
          ${this._healthPill(rec)}
          ${this._confBadge(s)}
        </div>
        <h3>${esc(s.title)}</h3>
        ${s.evidence?.does ? `<p class="does"><b>What it does:</b> ${esc(s.evidence.does)}</p>` : ""}
        ${s.description ? `<p><b>Why:</b> ${esc(s.description)}</p>` : ""}
        ${s.evidence?.exactly ? `<p class="small exactly"><b>Exactly:</b> ${esc(s.evidence.exactly)}</p>` : ""}
        ${s.evidence?.asked ? `<p class="small edited">You asked: “${esc(s.evidence.asked)}”${s.evidence.device ? ` (device: ${esc(s.evidence.device)})` : ""}</p>` : ""}
        ${this._edited(s)}
        ${this._replaySection(s)}
        ${s.target_automation ? `<p class="small">Automation: <code>${esc(s.target_automation)}</code></p>` : ""}
        ${this._editors(rec)}
        ${meta ? `<p class="small">${meta}</p>` : ""}
        ${historyHtml}
        ${rec.result?.manual ? `<div class="manual"><p>${esc(rec.result.instructions)}</p>
          ${rec.result.yaml ? `<pre>${esc(rec.result.yaml)}</pre><button class="primary" data-copy="${esc(rec.id)}" data-copy-kind="manual">${manualCopyLabel}</button>` : ""}</div>` : ""}
        ${buttons ? `<div class="actions">${buttons}</div>` : ""}
        ${this._feedbackBar(rec)}
        ${this._applyFix(rec)}
      </div>`;
  }

  _providerPill(d) {
    if (!d) return "";
    const p = d.provider || {};
    const configured = this._aiConfigured(d);
    const privacyBadge = d.privacy_mode === "anonymized"
      ? `<span class="pill privacy" title="Person and device tracker entities are pseudonymized before sending prompts">🛡️ Anonymized</span>`
      : "";
    if (!configured) {
      return `<span class="pill warn">AI not configured</span>
        ${privacyBadge}
        <a class="pill-link" href="/config/integrations/integration/automation_advisor">Configure AI</a>`;
    }
    const modeTag = p.is_local ? "🔒 Local" : "☁️ Cloud";
    const name = p.label || (d.ai_entity ? "Home Assistant AI Task" : "AI");
    const model = p.model || d.ai_entity || "";
    const label = model && model !== name ? `${modeTag} · ${name} (${model})` : `${modeTag} · ${name}`;
    return `<span class="pill ${p.is_local ? "local" : "cloud"}">${esc(label)}</span>
      ${privacyBadge}
      <button class="pill-btn" id="test-ai" ${this._testBusy ? "disabled" : ""}>${this._testBusy ? "Testing…" : "Test AI"}</button>
      <a class="pill-link" href="/config/integrations/integration/automation_advisor">Settings</a>`;
  }

  _testBanner() {
    const t = this._testResult;
    if (!t) return "";
    if (t.ok) {
      const count = Array.isArray(t.models) && t.models.length ? ` · ${t.models.length} model(s) available` : "";
      const loc = t.is_local ? "Local" : "Cloud";
      return `<div class="result ok-box">
        <button class="close" id="close-test" aria-label="Close test result">✕</button>
        <p><b>AI connection OK</b> (${esc(loc)} · ${esc(t.provider)}${t.model ? ` · ${esc(t.model)}` : ""}${esc(count)}).</p>
      </div>`;
    }
    return `<div class="error test-err">
      <button class="close" id="close-test" aria-label="Close test error">✕</button>
      <b>AI connection test failed:</b> ${esc(t.error || "Unknown error")}
    </div>`;
  }

  _cardsHtml() {
    const d = this._data;
    const allInTab = this._items(this._tab);
    const list = this._filteredItems(this._tab);
    const hasFilter = Boolean((this._filter.query || "").trim() || this._filter.category);
    const empty = hasFilter
      ? "No suggestions match your filter."
      : {
          pending: d?.last_run
            ? (this._aiConfigured(d)
                ? "No suggestions right now. Jarvis keeps watching in the background and asks the AI again on schedule."
                : "No suggestions: connect an AI provider first.")
            : "The first analysis runs a few minutes after start-up. You can also run it now.",
          dismissed: `Dismissed suggestions stay here for ${d?.retention_days ?? 30} days.`,
          accepted: "Nothing applied yet.",
        }[this._tab];
    const reportBanner = this._result && this._tab === "pending" ? this._report(this._result, true) : "";
    const body = d
      ? (list.length
          ? list.map((r) => this._card(r)).join("")
          : `<div class="empty">${empty}</div>${!this._result && this._tab === "pending" && !allInTab.length ? this._report(d.last_report, false) : ""}`)
      : `<div class="empty">Loading…</div>`;
    return `${reportBanner}${body}`;
  }

  _bindCardEvents(container) {
    if (!container) return;
    container.querySelector("#close-result")?.addEventListener("click", () => { this._result = null; this._renderCards(); });
    container.querySelector("#toggle-report")?.addEventListener("click", () => { this._open.__report = !this._open.__report; this._renderCards(); });
    container.querySelectorAll("[data-action]").forEach((b) => b.addEventListener("click", () => this._decide(b.dataset.id, b.dataset.action)));
    container.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
      const id = b.dataset.copy;
      const kind = b.dataset.copyKind || "manual";
      const rec = (this._data?.suggestions || []).find((r) => r.id === id);
      const text = kind === "yaml" ? rec?.yaml : rec?.result?.yaml;
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        this._copied[id] = kind;
        b.textContent = "Copied";
        setTimeout(() => {
          if (this._copied[id] === kind) {
            delete this._copied[id];
            if (b.isConnected) b.textContent = "Copy YAML";
          }
        }, 2000);
      } catch (e) {
        b.textContent = "Copy failed";
      }
    }));
    container.querySelectorAll("[data-fb-neg-toggle]").forEach((b) => b.addEventListener("click", () => {
      const id = b.dataset.fbNegToggle;
      this._negOpen[id] = !this._negOpen[id];
      this._renderCards();
    }));
    container.querySelectorAll("[data-fb-id]").forEach((b) => b.addEventListener("click", () => {
      this._feedback(b.dataset.fbId, b.dataset.fbRating, b.dataset.fbReason || null);
    }));
    container.querySelectorAll("[data-applyask]").forEach((t) => {
      t.addEventListener("input", () => { this._applyAsk[t.dataset.applyask].text = t.value; });
      t.addEventListener("blur", () => { if (this._deferred) setTimeout(() => this._render(), 0); });
    });
    container.querySelectorAll("[data-applygo]").forEach((b) => b.addEventListener("click", () => {
      const st = this._applyAsk[b.dataset.applygo];
      if (st?.text.trim()) this._askFix(b.dataset.entity, st.text.trim(), b.dataset.applygo);
    }));
    container.querySelectorAll("[data-edit]").forEach((b) => b.addEventListener("click", () => {
      const id = b.dataset.edit;
      this._editing[id] = this._editing[id] === b.dataset.mode ? null : b.dataset.mode;
      this._editErr[id] = null;
      this._render(true);
    }));
    container.querySelectorAll("[data-draft]").forEach((t) => {
      t.addEventListener("input", () => { this._drafts[t.dataset.draft] = t.value; });
      t.addEventListener("blur", () => { if (this._deferred) setTimeout(() => this._render(), 0); });
    });
    container.querySelectorAll("[data-ask]").forEach((t) => {
      t.addEventListener("input", () => { this._asks[t.dataset.ask] = t.value; });
      t.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && t.value.trim()) this._edit(t.dataset.ask, { instruction: t.value.trim() }, "ask"); });
      t.addEventListener("blur", () => { if (this._deferred) setTimeout(() => this._render(), 0); });
    });
    container.querySelectorAll("[data-save]").forEach((b) => b.addEventListener("click", () => {
      const id = b.dataset.save;
      const rec = (this._data?.suggestions || []).find((r) => r.id === id);
      this._edit(id, { yaml: this._drafts[id] ?? rec?.yaml ?? "" }, "save");
    }));
    container.querySelectorAll("[data-reset]").forEach((b) => b.addEventListener("click", () => { delete this._drafts[b.dataset.reset]; this._render(true); }));
    container.querySelectorAll("[data-ask-go]").forEach((b) => b.addEventListener("click", () => {
      const id = b.dataset.askGo;
      const text = (this._asks[id] || "").trim();
      if (text) this._edit(id, { instruction: text }, "ask");
    }));
  }

  _renderCards() {
    const panel = this.shadowRoot.getElementById("tab-panel");
    if (!panel) return;
    panel.innerHTML = this._cardsHtml();
    this._bindCardEvents(panel);
  }

  _render(force = false) {
    const active = this.shadowRoot.activeElement;
    if (!force && !this._forceNext && active && (active.tagName === "TEXTAREA" || active.tagName === "INPUT")) {
      if (active.id === "filter-query") {
        // Update tab counts and card list in-place without wiping the focused search box.
        const counts = { pending: this._items("pending").length, dismissed: this._items("dismissed").length, accepted: this._items("accepted").length };
        const labels = { pending: `Suggestions (${counts.pending})`, dismissed: `Dismissed (${counts.dismissed})`, accepted: `Applied (${counts.accepted})` };
        Object.entries(labels).forEach(([k, txt]) => {
          const btn = this.shadowRoot.getElementById(`tab-${k}`);
          if (btn) btn.textContent = txt;
        });
        this._renderCards();
        return;
      }
      this._deferred = true; // do not wipe what someone is typing; redraw when they leave the field
      return;
    }
    this._forceNext = false;
    this._deferred = false;
    const d = this._data;
    const aiReady = this._aiConfigured(d);
    const counts = { pending: this._items("pending").length, dismissed: this._items("dismissed").length, accepted: this._items("accepted").length };
    const catOptions = [
      ["", "All types"],
      ["ai_create", "Jarvis: new automation"],
      ["ai_modify", "Jarvis: fix an automation"],
      ["ai_built", "Jarvis: set up on request"],
      ["ai_remove", "Jarvis: remove an automation"],
      ["broken", "Broken automation"],
      ["trigger_action", "Reacts to a sensor"],
      ["auto_off", "Auto off"],
      ["routine", "Daily routine"],
      ["overridden", "You keep undoing it"],
      ["stuck_on", "Stays on too long"],
    ].map(([val, label]) => `<option value="${esc(val)}" ${this._filter.category === val ? "selected" : ""}>${esc(label)}</option>`).join("");

    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; background: var(--primary-background-color); min-height:100vh; color: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
        * { box-sizing: border-box; }
        .toolbar { display:flex; align-items:center; gap:8px; min-height:56px; padding:4px 12px; background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff); }
        .toolbar .title-wrap { display:flex; align-items:baseline; gap:10px; flex:1; min-width:0; flex-wrap:wrap; }
        .toolbar .title { font-size:20px; font-weight:500; }
        .toolbar .subtitle { font-size:13px; opacity:.82; }
        main { max-width: 900px; margin: 0 auto; padding: 16px; }
        .status { display:flex; flex-wrap:wrap; align-items:center; gap:10px; color: var(--secondary-text-color); font-size:14px; margin-bottom:12px; }
        .status .grow { flex:1; min-width:12px; }
        .provider-bar { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-bottom:12px; }
        .pill { display:inline-flex; align-items:center; gap:5px; font-size:12px; padding:4px 10px; border-radius:14px; background: var(--secondary-background-color); color: var(--primary-text-color); border:1px solid var(--divider-color); }
        .pill.local { border-color: rgba(67,160,71,.45); background: rgba(67,160,71,.12); }
        .pill.cloud { border-color: rgba(3,169,244,.45); background: rgba(3,169,244,.12); }
        .pill.privacy { border-color: rgba(156,39,176,.4); background: rgba(156,39,176,.1); }
        .pill.warn { border-color: rgba(255,152,0,.5); background: rgba(255,152,0,.14); }
        .pill-btn { font-size:12px; padding:4px 10px; border-radius:14px; border:1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); cursor:pointer; }
        .pill-link { font-size:12px; color: var(--primary-color); text-decoration:none; padding:4px 6px; }
        .pill-link:hover { text-decoration:underline; }
        .tabs-row { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; border-bottom:1px solid var(--divider-color); margin-bottom:16px; }
        .tabs { display:flex; gap:4px; overflow-x:auto; max-width:100%; }
        .tabs button { background:none; border:none; border-bottom:2px solid transparent; border-radius:0; color: var(--secondary-text-color); padding:10px 14px; font-size:14px; cursor:pointer; white-space:nowrap; }
        .tabs button.on { color: var(--primary-color); border-bottom-color: var(--primary-color); font-weight:500; }
        .filter-bar { display:flex; gap:8px; align-items:center; padding-bottom:6px; flex-wrap:wrap; max-width:100%; }
        .filter-bar input, .filter-bar select { font: inherit; font-size:13px; padding:6px 10px; border-radius:16px; border:1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); max-width:100%; }
        .filter-bar input { min-width: 190px; }
        .card { background: var(--card-background-color); border-radius: var(--ha-card-border-radius, 12px); border: 1px solid var(--divider-color); padding:16px; margin-bottom:12px; }
        .head { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
        .chip { font-size:12px; padding:2px 8px; border-radius:10px; background: var(--secondary-background-color); }
        .chip.review { background: rgba(255,152,0,.18); }
        .health { font-size:12px; padding:2px 8px; border-radius:10px; font-weight:500; }
        .health.ok { background: rgba(67,160,71,.16); color: var(--success-color, #2e7d32); }
        .health.bad { background: rgba(219,68,55,.16); color: var(--error-color); }
        .health.warn { background: rgba(255,152,0,.18); color: var(--warning-color, #e65100); }
        .health.monitoring { background: rgba(3,169,244,.14); color: var(--info-color, var(--primary-color)); }
        .conf { flex: 0 0 64px; height:6px; border-radius:3px; background: var(--divider-color); overflow:hidden; margin-left:auto; }
        .conf span { display:block; height:100%; background: var(--primary-color); }
        .pct { font-size:12px; color: var(--secondary-text-color); white-space:nowrap; }
        h3 { margin:10px 0 6px; font-size:17px; font-weight:500; }
        p { margin:6px 0; line-height:1.45; }
        .small { font-size:13px; color: var(--secondary-text-color); }
        .muted { opacity:.85; }
        pre { background: var(--secondary-background-color); padding:10px; border-radius:8px; overflow-x:auto; font-size:12px; }
        .actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }
        button { font: inherit; font-size:14px; border-radius:18px; padding:7px 16px; border:1px solid var(--divider-color); background:none; color: var(--primary-text-color); cursor:pointer; }
        button.primary { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, #fff); }
        button.danger { color: var(--error-color); border-color: var(--error-color); }
        button.danger-text { color: var(--error-color); border-color: transparent; }
        button.ghost { border-color: transparent; color: var(--secondary-text-color); }
        button.link { border:none; padding:0; color: var(--primary-color); font-size:13px; border-radius:0; }
        button[disabled] { opacity:.5; cursor:default; }
        .error { position:relative; background: rgba(219,68,55,.12); color: var(--error-color); padding:10px 36px 10px 12px; border-radius:8px; margin-bottom:12px; }
        .empty { color: var(--secondary-text-color); padding: 24px 4px; }
        code { font-size:12px; word-break:break-word; }
        a { color: var(--primary-color); }
        .manual { margin-top:10px; padding:10px 12px; border-radius:8px; background: rgba(3,169,244,.08); }
        .bad { color: var(--error-color); }
        .does { font-size:15px; }
        .fixbar { margin: 0 0 10px; }
        .fixcard select, textarea.problem { width:100%; margin-top:8px; font: inherit; font-size:14px; padding:8px 10px;
          border-radius:8px; border:1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
        textarea.problem { min-height:70px; resize: vertical; }
        .card.highlight { border-color: var(--primary-color); box-shadow: 0 0 0 2px var(--primary-color) inset; }
        .applyask { margin-top:10px; }
        .exactly { font-style: italic; }
        .edited { color: var(--primary-color); }
        .edit-row { display:flex; flex-wrap:wrap; gap:16px; margin-top:8px; }
        textarea.yaml { width:100%; min-height:240px; margin-top:8px; font: 12px/1.45 ui-monospace, Menlo, monospace;
          background: var(--secondary-background-color); color: var(--primary-text-color); border:1px solid var(--divider-color); border-radius:8px; padding:10px; resize: vertical; }
        .ask { display:flex; gap:8px; margin-top:8px; flex-wrap:wrap; }
        .ask input { flex:1 1 200px; min-width:0; max-width:100%; font: inherit; font-size:14px; padding:7px 12px; border-radius:18px; border:1px solid var(--divider-color);
          background: var(--card-background-color); color: var(--primary-text-color); }
        .live { background: var(--card-background-color); border:1px solid var(--primary-color); border-radius:12px; padding:12px 14px; margin-bottom:12px; }
        .live-head { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; }
        .steps { list-style:none; padding:0; margin:6px 0; font-size:14px; }
        .steps li { margin:3px 0; }
        .steps li.ok { color: var(--secondary-text-color); }
        .spin { display:inline-block; width:10px; height:10px; border:2px solid var(--primary-color); border-right-color:transparent; border-radius:50%; animation: sp 0.8s linear infinite; vertical-align:-1px; }
        @keyframes sp { to { transform: rotate(360deg); } }
        pre.stream { max-height: 220px; overflow-y:auto; white-space:pre-wrap; word-break:break-word; }
        .replay-compare { display:grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap:8px; margin:8px 0 4px; }
        .replay-compare .replay { margin:0; }
        .replay { font-size:13px; margin:8px 0 4px; padding:8px 10px; border-radius:8px; background: var(--secondary-background-color); border-left:3px solid var(--divider-color); }
        .replay.ok { border-left-color: var(--success-color, #43a047); }
        .replay.warn { border-left-color: var(--warning-color, #ffa600); }
        .replay.bad { border-left-color: var(--error-color); color: var(--primary-text-color); }
        .result { position:relative; background: rgba(3,169,244,.10); border:1px solid rgba(3,169,244,.35); border-radius:12px; padding:12px 40px 12px 14px; margin-bottom:12px; }
        .result.ok-box { background: rgba(67,160,71,.12); border-color: rgba(67,160,71,.4); }
        .result ul { margin:4px 0 8px; padding-left:20px; }
        .result li { margin:2px 0; }
        button.close { position:absolute; top:6px; right:6px; border:none; padding:4px 8px; color: var(--secondary-text-color); }
        .fb-row { display:flex; align-items:center; gap:6px; margin-top:10px; flex-wrap:wrap; }
        .icon-btn { font-size:13px; padding:3px 10px; border-radius:14px; border:1px solid var(--divider-color); background:none; }
        .icon-btn.on-pos { border-color: var(--success-color, #43a047); background: rgba(67,160,71,.14); }
        .icon-btn.on-neg { border-color: var(--error-color); background: rgba(219,68,55,.12); }
        .fb-reasons { display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-top:6px; }
        .chip-btn { font-size:12px; padding:3px 10px; border-radius:12px; border:1px solid var(--divider-color); background: var(--secondary-background-color); }
        .hist-details { margin-top:8px; }
        .hist-details summary { cursor:pointer; }
        .hist-list { margin:4px 0 0; padding-left:18px; }
        @media (max-width: 600px) {
          main { padding: 12px; }
          .replay-compare { grid-template-columns: 1fr; }
          .filter-bar { width: 100%; }
          .filter-bar input, .filter-bar select { flex: 1 1 100%; min-width: 0; width: 100%; }
          .ask button { width: 100%; }
          .conf { margin-left: 0; }
        }
      </style>
      <div class="toolbar">
        <ha-menu-button></ha-menu-button>
        <div class="title-wrap">
          <span class="title">Jarvis</span>
          <span class="subtitle">Home Automation AI</span>
        </div>
      </div>
      <main>
        <div class="status">
          <span>Last analysis: ${ago(d?.last_run)}${d?.last_stats ? ` · ${d.last_stats.events} events` : ""}</span>
          <span>Next: ${d?.manual_only ? "manual" : ago(d?.next_run)}</span>
          ${d?.test_mode ? `<span class="chip review">Test mode: existing automations ignored</span>` : ""}
          ${d?.source?.mode === "remote" ? `<span class="${d.source.connected ? "" : "bad"}">Source: ${esc(d.source.location || d.source.label)} · ${d.source.connected ? "connected" : "not connected"} · ${d.source.can_write ? "changes allowed" : "read-only"}</span>` : ""}
          <span class="grow"></span>
          <button class="ghost" id="clear" ${this._busy.__run || d?.running || !(d?.suggestions || []).length ? "disabled" : ""}>Clear all</button>
          <button class="primary" id="run" ${this._busy.__run || d?.running ? "disabled" : ""}>${this._busy.__run || d?.running ? "Analysing…" : "Analyse now"}</button>
        </div>
        <div class="provider-bar">
          ${this._providerPill(d)}
        </div>
        ${this._testBanner()}
        <div id="live"></div>
        ${d && !aiReady ? `<div class="result"><p><b>Connect an AI to get suggestions.</b> Jarvis designs automations and fixes checked against your history.
          Configure a local model (Ollama, LM Studio) or cloud provider (OpenAI, Anthropic, Google Gemini, HA AI Task) in
          <a href="/config/integrations/integration/automation_advisor">Jarvis → Configure</a>.</p></div>` : ""}
        ${this._error ? `<div class="error">${esc(this._error)}</div>` : ""}
        ${d?.last_error ? `<div class="error">Last analysis failed: ${esc(d.last_error)}</div>` : ""}
        ${d?.source?.error && !d.source.connected ? `<div class="error">Connection to ${esc(d.source.label)}: ${esc(d.source.error)}</div>` : ""}
        ${d && aiReady ? this._buildBox() + this._fixBox() : ""}
        <div class="tabs-row">
          <div class="tabs" role="tablist" aria-label="Suggestion status">
            <button id="tab-pending" role="tab" aria-selected="${this._tab === "pending" ? "true" : "false"}" aria-controls="tab-panel" data-tab="pending" class="${this._tab === "pending" ? "on" : ""}">Suggestions (${counts.pending})</button>
            <button id="tab-dismissed" role="tab" aria-selected="${this._tab === "dismissed" ? "true" : "false"}" aria-controls="tab-panel" data-tab="dismissed" class="${this._tab === "dismissed" ? "on" : ""}">Dismissed (${counts.dismissed})</button>
            <button id="tab-accepted" role="tab" aria-selected="${this._tab === "accepted" ? "true" : "false"}" aria-controls="tab-panel" data-tab="accepted" class="${this._tab === "accepted" ? "on" : ""}">Applied (${counts.accepted})</button>
          </div>
          <div class="filter-bar">
            <input id="filter-query" type="search" placeholder="Filter suggestions…" value="${esc(this._filter.query)}" aria-label="Filter suggestions">
            <select id="filter-cat" aria-label="Filter by category">${catOptions}</select>
          </div>
        </div>
        <div id="tab-panel" role="tabpanel" aria-labelledby="tab-${this._tab}">
          ${this._cardsHtml()}
        </div>
      </main>`;

    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) { menu.hass = this._hass; menu.narrow = this._narrow; }
    this._renderLive();

    const root = this.shadowRoot;
    root.getElementById("run")?.addEventListener("click", () => this._run());
    root.getElementById("clear")?.addEventListener("click", () => this._clear());
    root.getElementById("test-ai")?.addEventListener("click", () => this._testProvider());
    root.getElementById("close-test")?.addEventListener("click", () => { this._testResult = null; this._render(); });
    root.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => { this._tab = b.dataset.tab; this._render(); }));

    const fq = root.getElementById("filter-query");
    fq?.addEventListener("input", () => {
      this._filter.query = fq.value;
      this._renderCards();
    });
    const fc = root.getElementById("filter-cat");
    fc?.addEventListener("change", () => {
      this._filter.category = fc.value;
      this._renderCards();
    });

    this._bindCardEvents(root.getElementById("tab-panel"));

    root.getElementById("build-open")?.addEventListener("click", async () => {
      this._build.open = true; this._build.error = null;
      this._render(true);
      try { this._build.devices = await this._hass.callWS({ type: "automation_advisor/devices" }); }
      catch (e) { this._build.error = e.message || String(e); this._build.devices = []; }
      this._render(true);
    });
    root.getElementById("build-close")?.addEventListener("click", () => { this._build.open = false; this._render(true); });
    root.getElementById("build-notes-close")?.addEventListener("click", () => { this._build.notes = null; this._render(true); });
    root.getElementById("build-device")?.addEventListener("change", (ev) => { this._build.device = ev.target.value; });
    const req = root.getElementById("build-request");
    req?.addEventListener("input", () => {
      this._build.request = req.value;
      const go = root.getElementById("build-go");
      if (go) go.disabled = this._build.busy || !req.value.trim();
    });
    req?.addEventListener("blur", () => { if (this._deferred) setTimeout(() => this._render(), 0); });
    root.getElementById("build-go")?.addEventListener("click", () => this._askBuild());

    root.getElementById("fix-open")?.addEventListener("click", async () => {
      this._fix.open = true; this._fix.error = null;
      this._render(true);
      try { this._fix.list = await this._hass.callWS({ type: "automation_advisor/automations" }); }
      catch (e) { this._fix.error = e.message || String(e); this._fix.list = []; }
      this._render(true);
    });
    root.getElementById("fix-close")?.addEventListener("click", () => { this._fix.open = false; this._render(true); });
    root.getElementById("fix-auto")?.addEventListener("change", (ev) => { this._fix.automation = ev.target.value; this._render(true); });
    const prob = root.getElementById("fix-problem");
    prob?.addEventListener("input", () => {
      this._fix.problem = prob.value;
      const go = root.getElementById("fix-go");
      if (go) go.disabled = this._fix.busy || !this._fix.automation || !prob.value.trim();
    });
    prob?.addEventListener("blur", () => { if (this._deferred) setTimeout(() => this._render(), 0); });
    root.getElementById("fix-go")?.addEventListener("click", () => this._askFix(this._fix.automation, this._fix.problem.trim()));
  }
}

customElements.define("automation-advisor-panel", AutomationAdvisorPanel);
