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

function clock(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? t : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${t}`;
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
    // Live control (real-time AI). `available` stays null until the first status call answers.
    this._rt = {
      gemKey: "", gemOpen: false, gemWanted: false, notes: null,
      status: null, available: null, error: null, pending: null, request: "", area: "",
      result: null, info: null, exportedYaml: null, exportedCatalog: null, openRec: {},
      intentKey: "", intentMin: "60", kevOpen: false, kevUrl: "", kevModel: "kev-latest",
      scoreboard: null, takeoverOpen: false, candidates: null, preview: {},
    };
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) {
      this._load();
      this._rtLoad();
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
    if (this._unsubRt) this._unsubRt.then((u) => u()).catch(() => {});
    clearInterval(this._tick);
    clearTimeout(this._rtTimer);
    this._rtTimer = null;
    this._unsub = null;
    this._unsubLive = null;
    this._unsubRt = null;
  }

  connectedCallback() {
    if (this._hass && !this._unsub) { this._subscribe(); this._rtLoad(); }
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
    this._unsubRt = this._hass.connection.subscribeMessage(() => this._rtSoon(), { type: "automation_advisor/realtime/subscribe" });
    this._unsubRt.catch(() => {});  // older backend or not admin: the rest of the panel keeps working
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
    if (s.evidence?.from_live) return "Jarvis: from live control";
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
    if (!panel || this._tab === "live") return;  // Live control draws its own content
    panel.innerHTML = this._cardsHtml();
    this._bindCardEvents(panel);
  }

  // ---------------------------------------------------------------- Live control (real-time AI)

  _rtSoon() {
    if (this._rtTimer) return;  // at most ~2 status fetches per second
    const wait = Math.max(0, 500 - (Date.now() - (this._rtLast || 0)));
    this._rtTimer = setTimeout(() => { this._rtTimer = null; this._rtLoad(); }, wait);
  }

  async _rtLoad(force = false) {
    const rt = this._rt;
    const was = { available: rt.available, enabled: !!rt.status?.enabled };
    this._rtLast = Date.now();
    try {
      rt.status = await this._hass.callWS({ type: "automation_advisor/realtime/status", records: 50 });
      rt.available = true;
      rt.loadError = null;
    } catch (e) {
      if (rt.available === null) rt.available = false;  // older backend or not admin: hide the tab
      rt.loadError = e.message || String(e);
    }
    if (force || this._tab === "live" || was.available !== rt.available || was.enabled !== !!rt.status?.enabled) this._render(force);
  }

  async _rtControl(action, extra = {}) {
    const rt = this._rt;
    if (action === "reset" && !confirm("Reset Live control to the default decisions? Everything it learned from history and every AI change is dropped.")) return;
    rt.pending = action; rt.error = null; rt.result = null; rt.info = null;
    this._render(true);
    try {
      const res = await this._hass.callWS({ type: "automation_advisor/realtime/control", action, ...extra });
      if (action === "propose") {
        if (res?.result && res.result.ok === false) {
          rt.result = `The AI's answer was not usable${res.result.problems?.length ? `: ${res.result.problems.join("; ")}` : "."}${res.result.notes ? ` ${res.result.notes}` : ""}`;
        } else rt.request = "";
      } else if (action === "export_yaml" && res?.result) {
        rt.exportedYaml = res.result.yaml || (res.result.config ? toYaml(res.result.config) : null);
        if (!rt.exportedYaml) rt.info = res.result.reason || "This decision has no static YAML equivalent.";
      } else if (action === "export_kev" && res?.result) {
        rt.info = `Exported Kev JSONL: ${res.result.train ?? 0} train, ${res.result.eval ?? 0} eval records${res.result.path ? ` (${res.result.path})` : ""}.`;
      } else if (action === "export_catalog" && res?.result) {
        rt.exportedCatalog = res.result.catalog || null;
        const nEnt = Object.keys(rt.exportedCatalog?.entities || {}).length;
        const nArea = (rt.exportedCatalog?.areas || []).length;
        rt.info = `Exported catalog (${nArea} areas, ${nEnt} entities)${res.result.path ? ` to ${res.result.path}` : ""}.`;
      } else if (action === "scoreboard" && res?.result) {
        rt.scoreboard = res.result;
      } else if (action === "takeover_candidates" && res?.result) {
        rt.candidates = res.result.candidates || [];
      } else if (action === "takeover_preview" && res?.result) {
        if (extra.automation) rt.preview[extra.automation] = res.result;
      } else if (action === "takeover" || action === "revert_takeover") {
        rt.info = action === "takeover"
          ? `AI took over ${extra.automation}. You can revert it anytime.`
          : `Reverted ${extra.automation} back to Home Assistant.`;
        if (rt.takeoverOpen) {
          try {
            const c = await this._hass.callWS({ type: "automation_advisor/realtime/control", action: "takeover_candidates" });
            rt.candidates = c?.result?.candidates || rt.candidates;
          } catch (_) {}
        }
      } else if (action === "feedback_wrong") {
        rt.info = this._rt.status?.brain === "gemini" ? "Noted. Gemini is told about it from the next decision on, and the device is left alone for a while."
          : extra.auto_heal ? "Recorded feedback and drafted an AI fix proposal below." : "Recorded negative feedback — online posterior updated immediately.";
      } else if (action === "rollback") {
        rt.info = "Rolled back decision graph.";
      } else if (action === "set_brain") {
        rt.info = extra.brain === "gemini" ? "Gemini decides from now on." : "The local model decides from now on. Nothing is sent to Google.";
      } else if (action === "configure_gemini") {
        if ("api_key" in extra) { rt.gemKey = ""; rt.info = extra.api_key ? "API key saved." : "API key removed."; }
        if ("notes" in extra) { rt.notes = null; rt.info = "Saved. Gemini reads this with every decision."; }
      } else if (action === "configure_kev") {
        rt.kevOpen = false;
        rt.info = extra.url ? `Connected Kev endpoint ${extra.url}.` : "Disconnected external Kev server (using local online posterior).";
      }
      if (res?.status && rt.status) {
        const { records, ...rest } = res.status;  // keep the record list from the last full status
        Object.assign(rt.status, rest);
      }
    } catch (e) {
      rt.error = e.message || String(e);
    }
    rt.pending = null;
    await this._rtLoad(true);
  }

  _rtName(entityId) {
    if (!entityId) return "";
    const root = (this._rt.status?.roots || []).find((r) => r.target === entityId && r.name);
    return root?.name || this._hass?.states?.[entityId]?.attributes?.friendly_name || entityId;
  }

  _rtArea(id) {
    return (this._rt.status?.roots || []).find((r) => r.area_id === id && r.area_name)?.area_name || id;
  }

  _rtAction(a, target) {
    const d = a.data || {};
    const bits = Object.entries(d).map(([k, v]) => {
      if (k === "brightness_pct" || k === "position" || k === "percentage") return `${Math.round(v)}%`;
      if (k === "brightness") return `${Math.round(v / 2.55)}%`;
      if (k === "temperature") return `${v}°`;
      return `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`;
    });
    const who = a.entity_id && a.entity_id !== target ? ` ${this._rtName(a.entity_id)}` : "";
    return `${a.service}${who}${bits.length ? " " + bits.join(" ") : ""}`;
  }

  _rtTrain(s) {
    const rep = s.train_report;
    if (!rep && !s.last_train) return "";
    let body = "";
    if (rep && typeof rep === "object") {
      const head = rep.summary || rep.headline || rep.message || rep.reason;
      const scalars = Object.entries(rep)
        .filter(([k, v]) => !["summary", "headline", "message", "reason", "ok"].includes(k) && (v === null || typeof v !== "object"))
        .map(([k, v]) => `${esc(k.replace(/_/g, " "))}: ${esc(v)}`)
        .concat(Array.isArray(rep.promoted) ? [`promoted: ${rep.promoted.length}`] : [])
        .concat(rep.roots && typeof rep.roots === "object" ? [`decisions looked at: ${Object.keys(rep.roots).length}`] : []).join(" · ");
      body = `${head ? `<p class="small">${esc(head)}</p>` : ""}${scalars ? `<p class="small">${scalars}</p>` : ""}
        <details data-open="rt-train" ${this._open["rt-train"] ? "open" : ""}><summary class="small">Full report</summary><pre>${esc(JSON.stringify(rep, null, 2))}</pre></details>`;
    } else if (rep) body = `<p class="small">${esc(rep)}</p>`;
    return `<div class="rtbox"><p class="small"><b>Last learned from history:</b> ${ago(s.last_train)}</p>${body}</div>`;
  }

  _rtProposal(p, busy) {
    if (!p) return "";
    const decs = p.graph?.decisions || {};
    const changed = p.changed || [];
    const notes = Array.isArray(p.notes) ? p.notes.join(" ") : p.notes;
    const json = JSON.stringify(Object.fromEntries(changed.map((id) => [id, decs[id] ?? null])), null, 2);
    return `<div class="rtbox proposal">
      <p><b>The AI proposes ${changed.length} change${changed.length === 1 ? "" : "s"}</b> <span class="small">${ago(p.ts)}</span></p>
      ${p.request ? `<p class="small edited">You asked: “${esc(p.request)}”</p>` : ""}
      ${notes ? `<p class="small">${esc(notes)}</p>` : ""}
      ${changed.length ? `<ul class="small">${changed.map((id) => `<li><code>${esc(id)}</code>${decs[id]?.description ? ` — ${esc(decs[id].description)}` : ""}</li>`).join("")}</ul>` : `<p class="small">No decision changes.</p>`}
      ${changed.length ? `<details data-open="rt-json" ${this._open["rt-json"] ? "open" : ""}><summary class="small">Show the decisions (JSON)</summary><pre>${esc(json)}</pre></details>` : ""}
      <div class="actions">
        <button class="primary" data-rt="apply_proposal" ${busy ? "disabled" : ""}>${this._rt.pending === "apply_proposal" ? "Applying…" : "Apply"}</button>
        <button class="ghost" data-rt="discard_proposal" ${busy ? "disabled" : ""}>Discard</button>
      </div></div>`;
  }

  _rtRecord(r, busy) {
    const key = `${r.ts}|${r.root}`;
    const open = !!this._rt.openRec[key];
    const status = String(r.status || "");
    const cls = status.startsWith("skipped") ? "skip" : status;
    const acts = (r.actions || []).map((a) => this._rtAction(a, r.target)).join(", ");
    const trace = (r.trace || []).map((st) => {
      const out = typeof st.output === "number" ? Math.round(st.output * 100) / 100 : st.output ?? "—";
      const conf = typeof st.confidence === "number" ? ` <span class="small">(${Math.round(st.confidence * 100)}%)</span>` : "";
      const probs = st.probs ? Object.entries(st.probs).map(([k, v]) => `${k} ${Math.round(v * 100)}%`).join(", ") : "";
      return `<div class="tstep" style="padding-left:${Math.max(0, st.depth || 0) * 16}px" title="${esc(probs)}"><code>${esc(st.decision_id)}</code> → <b>${esc(out)}</b>${conf}${probs ? ` <span class="small">[${esc(probs)}]</span>` : ""}</div>`;
    }).join("");
    const gem = String(r.root || "").startsWith("gemini:");
    const canFeedback = (status === "acted" || (status === "shadow" && !gem)) && r.root && r.target;
    return `<div class="rtrec">
      <button class="rtrec-head" data-rtrec="${esc(key)}" aria-expanded="${open}">
        <span class="small rttime">${esc(clock(r.ts))}</span>
        <span class="rtname">${esc(this._rtName(r.target) || (gem && this._rtArea(r.root.slice(7))) || r.root)}</span>
        <span class="chip rt-${esc(cls)}">${esc(status)}</span>
        <span class="small rtact">${esc([acts, status === "skipped:error" || !acts ? r.reason : ""].filter(Boolean).join(" · "))}</span>
        <span class="small rtmeta">${esc([r.trigger ? (r.trigger === "tick" ? "timer" : this._rtName(r.trigger)) : "", r.latency_ms != null ? `${Math.round(r.latency_ms * 100) / 100} ms` : ""].filter(Boolean).join(" · "))}</span>
      </button>
      ${open ? `<div class="rttrace">${r.reason && acts ? `<p class="small">${esc(r.reason)}</p>` : ""}${trace || `<p class="small">No trace.</p>`}
        ${canFeedback ? `<div class="actions">
          <button class="ghost" data-rtwrong="${esc(r.root)}" data-target="${esc(r.target)}" data-ts="${esc(r.ts)}" ${busy ? "disabled" : ""}>That was wrong</button>
          ${String(r.root).startsWith("gemini:") ? "" : `<button class="link" data-rtheal="${esc(r.root)}" data-target="${esc(r.target)}" data-ts="${esc(r.ts)}" ${busy ? "disabled" : ""}>Wrong — draft AI fix</button>`}
        </div>` : ""}</div>` : ""}
    </div>`;
  }

  _rtScorePills(sc, kind) {
    if (!sc) return "";
    const bits = [];
    if (sc.kev_agreement_rate != null && sc.kev_scored > 0) {
      const pct = Math.round(sc.kev_agreement_rate * 100);
      bits.push(`<span class="chip ${pct >= 80 ? "rt-acted" : pct >= 60 ? "rt-shadow" : "rt-skip"}" title="Kev shadow agreement vs actual confirmed/overridden/person outcomes (${sc.kev_agreed}/${sc.kev_scored})">Kev ${pct}% (${sc.kev_scored})</span>`);
    } else if (sc.kev_vs_local_rate != null && sc.kev_vs_local_total > 0) {
      const pct = Math.round(sc.kev_vs_local_rate * 100);
      bits.push(`<span class="chip rt-shadow" title="Kev agreement vs local engine decisions (${sc.kev_vs_local_agreed}/${sc.kev_vs_local_total})">Kev~local ${pct}% (${sc.kev_vs_local_total})</span>`);
    } else if (sc.kev_predictions > 0) {
      bits.push(`<span class="chip" title="Recorded Kev shadow predictions waiting for matched outcomes">Kev ${sc.kev_predictions} shadow</span>`);
    }
    if (sc.observations > 0) {
      const ovPct = Math.round((sc.override_rate || 0) * 100);
      bits.push(`<span class="chip ${ovPct >= 20 ? "rt-skip" : ""}" title="${sc.confirmed ?? 0} confirmed · ${sc.overridden ?? 0} overridden · ${sc.missed ?? 0} missed · ${sc.reon ?? 0} re-on">${kind === "area" ? `${sc.observations} obs · ` : ""}ov ${ovPct}%</span>`);
    }
    return bits.join(" ");
  }

  _rtRooms(s, busy) {
    const roots = s.roots || [];
    const areas = s.areas || [];
    const areaMap = Object.fromEntries(areas.map((a) => [a.id, a]));
    const roomModes = s.room_modes || {};
    const sb = this._rt.scoreboard || s.scoreboard || null;
    const sbRoots = sb?.roots || {};
    const sbAreas = sb?.areas || {};
    const groups = new Map();
    for (const r of roots) {
      const aid = r.area_id || "_other";
      if (!groups.has(aid)) groups.set(aid, []);
      groups.get(aid).push(r);
    }
    if (!groups.size) {
      return `<p class="small">Nothing controlled yet. Rooms need a presence, humidity, temperature, or cover sensor—or teach it below.</p>`;
    }
    const stageLabels = { 1: "Stage 1: Assisted", 2: "Stage 2: Blended", 3: "Stage 3: Full AI" };
    return Array.from(groups.entries()).map(([aid, items]) => {
      const a = areaMap[aid];
      const title = a?.name || items[0]?.area_name || (aid === "_other" ? "Whole Home / Unassigned" : aid);
      const rmode = roomModes[aid] || a?.mode || "auto";
      const asc = sbAreas[aid];
      const pills = [];
      if (a?.occupied === true) pills.push(`<span class="chip rt-acted">occupied</span>`);
      else if (a?.occupied === false) pills.push(`<span class="chip">empty</span>`);
      if (a?.dark === true) pills.push(`<span class="chip">dark</span>`);
      if (a?.temp != null) pills.push(`<span class="chip">${Math.round(a.temp)}°</span>`);
      if (a?.humidity != null) pills.push(`<span class="chip">${Math.round(a.humidity)}% RH</span>`);
      if (a?.media_playing) pills.push(`<span class="chip rt-shadow">media</span>`);
      const vscale = (s.vacancy_scale || {})[aid];
      if (vscale && Math.abs(vscale - 1) > 0.05) pills.push(`<span class="chip" title="Adaptive vacancy timeout multiplier">vac ×${Math.round(vscale * 10) / 10}</span>`);
      const scorePills = this._rtScorePills(asc, "area");
      if (scorePills) pills.push(scorePills);
      const agrad = asc?.graduation;
      const roomGradBtn = agrad && agrad.action !== "stay"
        ? `<button class="${agrad.action === "promote" ? "primary" : "danger"}" style="padding:3px 10px;font-size:12px" data-rtgradroom="${esc(aid)}" data-stage="${esc(agrad.recommended_stage)}" ${busy ? "disabled" : ""} title="${esc(agrad.reason || "")}">${agrad.action === "promote" ? `Graduate → Stage ${agrad.recommended_stage}` : `Demote → Stage ${agrad.recommended_stage}`}</button>`
        : "";
      const modeCtrl = aid !== "_other" ? `<div class="seg" role="group" aria-label="Room mode">
        ${["auto", "shadow", "paused"].map((m) => `<button class="${rmode === m ? "on" : ""}" data-rtroom="${esc(aid)}" data-mode="${m}" ${busy ? "disabled" : ""}>${m}</button>`).join("")}
      </div>` : "";
      const gemini = s.brain === "gemini";
      const pendingOff = s.gemini?.pending_off || {};
      const rows = items.map((r) => {
        if (gemini) {
          const off = pendingOff[r.target];
          const st = this._hass?.states?.[r.target]?.state;
          return `<li class="rtdev"><div class="rtdev-main">
            <b>${esc(r.name || this._rtName(r.target))}</b>
            ${st ? `<span class="chip ${st === "on" ? "rt-acted" : ""}">${esc(st)}</span>` : ""}
            ${off ? `<span class="chip rt-planned" title="Gemini chose ${Math.round(off.after_s / 6) / 10} min after the last motion">off at ${esc(clock(off.due))}</span>` : ""}
            ${r.blocked ? `<span class="chip rt-skip" title="An enabled automation controls it, so Gemini leaves it alone">automation</span>` : ""}
            ${r.shadow && !r.blocked ? `<span class="chip rt-shadow" title="This kind of device is not switched on under Live domains">shadow</span>` : ""}
          </div></li>`;
        }
        const stg = r.stage || 1;
        const mtype = r.model_type || "prior";
        const obs = r.observations ? ` · ${r.observations} obs` : "";
        const rsc = sbRoots[r.id];
        const rgrad = rsc?.graduation;
        const rootGradBtn = rgrad && rgrad.action !== "stay"
          ? `<button class="${rgrad.action === "promote" ? "primary" : "danger"}" style="padding:3px 10px;font-size:12px" data-rtgradroot="${esc(r.id)}" data-stage="${esc(rgrad.recommended_stage)}" ${busy ? "disabled" : ""} title="${esc(rgrad.reason || "")}">${rgrad.action === "promote" ? `→ Stage ${rgrad.recommended_stage}` : `Demote → S${rgrad.recommended_stage}`}</button>`
          : "";
        return `<li class="rtdev">
          <div class="rtdev-main">
            <b>${esc(r.name || this._rtName(r.target) || r.id)}</b>
            <span class="chip">${esc(mtype)}${esc(obs)}</span>
            ${this._rtScorePills(rsc, "root")}
            ${r.blocked ? `<span class="chip rt-skip" title="Controlled by an existing automation (evaluated in shadow)">automation</span>` : ""}
            ${r.description ? `<div class="small">${esc(r.description)}</div>` : ""}
          </div>
          <div class="rtdev-ctrls">
            ${rootGradBtn}
            <select class="rtstage" data-rtstage="${esc(r.id)}" ${busy ? "disabled" : ""} title="AI autonomy stage">
              ${[1, 2, 3].map((n) => `<option value="${n}" ${stg === n ? "selected" : ""}>${stageLabels[n]}</option>`).join("")}
            </select>
            <button class="ghost" data-rtyaml="${esc(r.id)}" ${busy ? "disabled" : ""} title="Export static HA automation YAML">YAML</button>
          </div>
        </li>`;
      }).join("");
      return `<div class="rtroom">
        <div class="rtroom-head"><b>${esc(title)}</b><span class="rtpills">${pills.join(" ")}</span>${roomGradBtn}${modeCtrl}</div>
        <ul class="rtlist">${rows}</ul>
      </div>`;
    }).join("");
  }

  _rtTakeoverPicker(busy) {
    const rt = this._rt;
    if (!rt.takeoverOpen) return "";
    if (rt.candidates === null) {
      return `<div class="rtbox"><p class="small"><span class="spin"></span> Loading automations that match AI-controlled devices…</p></div>`;
    }
    if (!rt.candidates.length) {
      return `<div class="rtbox"><p class="small">No existing Home Assistant automations currently target AI-controlled devices.</p></div>`;
    }
    const rows = rt.candidates.map((c) => {
      const pv = rt.preview[c.automation];
      const pvHtml = pv ? `<div class="replay ${pv.false_actions > 2 ? "warn" : "ok"}" style="margin-top:6px">
        <b>Replay preview (${Math.round((pv.days || 0) * 10) / 10}d):</b>
        Automation acted <b>${pv.automation_actions ?? 0}×</b> · Person acted <b>${pv.person_actions ?? 0}×</b> ·
        AI would act <b>${pv.ai_actions ?? 0}×</b> (agreed w/ auto: ${pv.agreed_automation ?? 0}, w/ person: ${pv.agreed_person ?? 0},
        helpful off: ${pv.helpful_off ?? 0}, false: ${pv.false_actions ?? 0}${pv.saved_min ? `, ~${pv.saved_min} min saved` : ""})
      </div>` : "";
      return `<li class="rtdev" style="flex-direction:column;align-items:stretch">
        <div class="rtrow" style="margin:0;flex-wrap:wrap">
          <div style="flex:1;min-width:180px">
            <b>${esc(c.alias || c.automation)}</b>
            <span class="chip ${c.taken_over ? "rt-acted" : (c.enabled ? "rt-skip" : "")}">${c.taken_over ? "taken over" : (c.enabled ? "enabled" : "disabled")}</span>
            ${(c.uncontrolled || []).length ? `<span class="chip rt-skip" title="This automation also controls entities without AI roots: ${esc(c.uncontrolled.join(", "))}">+${c.uncontrolled.length} extra target(s)</span>` : ""}
            <div class="small"><code>${esc(c.automation)}</code> · targets: ${esc((c.targets || []).map((t) => this._rtName(t)).join(", "))}</div>
          </div>
          <div class="rtdev-ctrls">
            ${rt.status?.brain === "gemini" ? "" : `<button class="ghost" data-rtpreview="${esc(c.automation)}" ${busy ? "disabled" : ""}>${rt.pending === "takeover_preview" ? "Replaying…" : "Preview replay"}</button>`}
            ${c.taken_over
              ? `<button class="ghost" data-rtrevert="${esc(c.automation)}" ${busy ? "disabled" : ""}>Revert</button>`
              : `<button class="primary" data-rttakeover="${esc(c.automation)}" ${busy ? "disabled" : ""}>Take over</button>`}
          </div>
        </div>
        ${pvHtml}
      </li>`;
    }).join("");
    return `<div class="rtbox">
      <p class="small"><b>Hand existing automations to AI</b> — disables the HA automation (never deletes it) and records its prior state for clean 1-click revert.</p>
      <ul class="rtlist">${rows}</ul>
    </div>`;
  }

  _rtBrain(s) {
    const rt = this._rt;
    const g = s.gemini || {};
    const gemini = s.brain === "gemini";
    const dis = rt.pending ? "disabled" : "";
    const open = rt.gemOpen || (!gemini && !g.has_key && rt.gemWanted);
    const down = gemini && g.last_error ? `<div class="replay warn" style="margin-top:8px"><b>Gemini is not answering</b>${g.down_since ? ` (since ${ago(g.down_since)})` : ""}: ${esc(g.last_error)}.
      ${g.fallback_local ? "The local model decides until it is back." : "Until it is back nothing is switched on. Switch-offs already planned still happen."}</div>` : "";
    return `<div class="rtrow" style="flex-wrap:wrap"><span class="small"><b>Decided by:</b></span>
        <div class="seg" role="group" aria-label="Decided by" style="margin-left:0">
          <button class="${gemini ? "on" : ""}" data-rtbrain="gemini" ${dis}>Gemini Decision 2</button>
          <button class="${gemini ? "" : "on"}" data-rtbrain="local" ${dis}>Local model</button>
        </div>
        <button class="link" id="rt-gem-toggle" style="margin-left:auto">${open ? "Close Gemini settings" : "Gemini settings"}</button></div>
      ${down}
      ${open ? `<div class="rtbox">
        <p class="small">On every event, the state of that room is sent to Google: device names, what is on, whether someone is in each room, how many people are home, time, weather and recent changes. On the free tier Google may use it to improve its products; on the paid tier it does not.</p>
        <div class="ask">
          <input type="password" id="rt-gem-key" autocomplete="off" aria-label="Gemini API key" placeholder="${g.own_key ? "Saved. Paste a new key to replace it" : g.has_key ? "Using the key of your Google AI provider" : "Gemini API key"}" value="${esc(rt.gemKey)}">
          <button class="primary" id="rt-gem-save" ${dis}>Save key</button>
          ${g.own_key ? `<button class="ghost" id="rt-gem-remove" ${dis}>Remove</button>` : ""}
        </div>
        <div class="rtrow" style="flex-wrap:wrap"><label class="small" for="rt-gem-conf">Only act when Gemini is at least</label>
          <select id="rt-gem-conf" ${dis}>${[0.5, 0.6, 0.7, 0.8, 0.9].map((v) => `<option value="${v}" ${Math.abs((g.min_confidence ?? 0.6) - v) < 0.01 ? "selected" : ""}>${Math.round(v * 100)}%</option>`).join("")}</select><span class="small">sure</span></div>
        <div class="rtrow"><button class="switch ${g.fallback_local ? "on" : ""}" id="rt-gem-fallback" role="switch" aria-checked="${!!g.fallback_local}" aria-label="Local model as a fallback" ${dis}></button>
          <span class="small">Let the local model (built-in rules plus what it learned) decide while Gemini can't be reached</span></div>
        <div class="rtrow"><button class="switch ${g.write_fallback !== false ? "on" : ""}" id="rt-gem-writer" role="switch" aria-checked="${g.write_fallback !== false}" aria-label="Gemini Helium as a second automation writer" ${dis}></button>
          <span class="small">Let Gemini Helium write an automation when your own AI is not set up or fails. This sends Google your device list with entity IDs.</span></div>
      </div>` : ""}`;
  }

  _rtWishes(g, busy) {
    const rt = this._rt;
    const text = rt.notes ?? g.notes ?? "";
    return `<div class="card fixcard"><h3>What Gemini should know</h3>
      <p class="small">Your wishes in plain words. They go along with every decision.</p>
      <textarea id="rt-notes" class="problem" aria-label="What Gemini should know" maxlength="4000" placeholder="e.g. The kitchen lights can go off quickly. / Keep it dim after 11 pm. / The shop extension cords power tools: never switch them.">${esc(text)}</textarea>
      <div class="actions"><button class="primary" id="rt-notes-save" ${busy || text === (g.notes ?? "") ? "disabled" : ""}>Save</button></div></div>`;
  }

  _rtHandoffs(g) {
    const list = g.handoffs || [];
    if (!list.length) return "";
    const label = (h) => {
      if (h.status === "building") return ["rt-shadow", "the AI is writing it…"];
      if (h.status === "failed") return ["rt-skip", "could not be written"];
      if (h.status === "suggested") return h.suggestion_status === "accepted" ? ["rt-acted", "created"] : h.suggestion_status === "dismissed" ? ["", "dismissed"]
        : h.suggestion_status === "pending" ? ["rt-acted", "ready to review"] : ["", "expired"];
      return ["", "not yet"];
    };
    return `<div class="card"><h3>Should this be an automation?</h3>
      <p class="small">Gemini is asked after each action. On yes, your own AI (or Gemini Helium) writes the automation from the recorded decisions and it waits under Suggestions.</p>
      <ul class="rtlist">${list.map((h) => {
        const [cls, text] = label(h);
        const e = h.evidence || {};
        return `<li class="rtdev"><div class="rtdev-main"><b>${esc(h.title || `${h.area_name}: ${(h.targets || []).map((t) => this._rtName(t)).join(", ")}`)}</b>
          <span class="chip ${cls}">${esc(text)}</span> <span class="chip">${Math.round((h.p || 0) * 100)}% yes</span>
          <div class="small">${esc(h.event === "presence" ? "on motion" : String(h.event).replace(/_/g, " "))} · done ${e.times_it_acted ?? 0}× on ${e.different_days ?? 0} day(s), undone ${e.times_people_undid_it ?? 0}×${h.written_by ? ` · written by ${esc(h.written_by)}` : ""} · ${ago(h.ts)}</div>
          ${h.error ? `<div class="small bad">${esc(h.error)}</div>` : ""}</div>
          ${h.suggestion_status === "pending" ? `<div class="rtdev-ctrls"><button class="primary" data-rtreview="1">Review</button></div>` : ""}</li>`;
      }).join("")}</ul></div>`;
  }

  _rtSection() {
    const rt = this._rt;
    const s = rt.status;
    const err = rt.error ? `<div class="error">${esc(rt.error)}</div>` : "";
    const info = rt.info ? `<div class="result">${esc(rt.info)}</div>` : "";
    if (rt.available === null) return `<div class="empty">Loading…</div>`;
    if (!s) return `<div class="error">Live control is not available: ${esc(rt.loadError || "no answer from Home Assistant")}</div>`;
    const sw = (id, on, label) => `<button class="switch ${on ? "on" : ""}" id="${id}" role="switch" aria-checked="${on}" aria-label="${esc(label)}"
      ${rt.pending || !s.supported ? "disabled" : ""}></button>`;
    const kev = s.kev;
    const kevConfigured = !!(kev?.configured || kev?.base_url || kev?.url);
    const kevOnline = !!(kev?.online ?? kev?.available ?? kev?.provider_available);
    const kevBadge = kevConfigured
      ? `<span class="chip ${kevOnline ? "rt-acted" : "rt-skip"}" title="${esc(kev.last_error || kev.base_url || kev.url || "")}">Kev: ${kevOnline ? `${kev.model || "online"}${kev.last_latency_ms != null ? ` (${Math.round(kev.last_latency_ms)} ms)` : ""}${kev.hits ? ` · ${kev.hits} hits` : ""}` : "offline → local fallback"}</span>`
      : `<span class="chip">System 1: local posterior</span>`;
    const kevOfflineAlert = kevConfigured && !kevOnline
      ? `<div class="replay warn" style="margin-top:8px"><b>Kev server is offline</b>${kev.offline_since ? ` (since ${ago(kev.offline_since)})` : ""}${kev.last_error ? ` — ${esc(kev.last_error)}` : ""}. Live Control is safely falling back to your local online posterior until Kev reconnects.</div>`
      : "";
    const gemini = s.brain === "gemini";
    const g = s.gemini || {};
    const gemBadge = `<span class="chip ${g.last_error ? "rt-skip" : "rt-acted"}">${g.last_error ? "Gemini: not answering" : `Gemini Decision 2${g.median_latency_ms != null ? ` · ${Math.round(g.median_latency_ms)} ms` : ""}`}</span>`;
    const head = `<div class="card">
      <div class="rtrow">${sw("rt-enable", s.enabled, "Live control")}<h3 class="rttitle">Live control</h3>${gemini ? gemBadge : kevBadge}${s.busy ? `<span class="small"><span class="spin"></span> ${esc(s.busy)}…</span>` : ""}</div>
      <p class="small">${gemini ? "When something happens in a room, Gemini decides what to do with the lights, blinds, fans, heating and media there: on or off, how bright, and how long after the last motion to switch off."
        : "A model inside Home Assistant decides, starting from built-in rules and learning from what people do."}</p>
      ${s.supported ? this._rtBrain(s) : ""}
      ${gemini ? "" : kevOfflineAlert}
      ${s.supported ? `<div class="rtrow">${sw("rt-shadow", s.shadow, "Shadow mode")}<span>Shadow mode (decide and log, don't act)</span>
        ${gemini ? "" : `<button class="link" id="rt-kev-toggle" style="margin-left:auto">${rt.kevOpen ? "Close Kev settings" : "Configure Kev server"}</button>`}</div>` : ""}
      ${rt.kevOpen && !gemini ? `<div class="rtbox">
        <p class="small"><b>Kev System-1 Server</b> (Mac MLX via <code>scripts/kev_lan.sh</code> or Raspberry Pi 5 container, <code>/v1/systemone</code>)</p>
        <div class="ask">
          <input type="text" id="rt-kev-url" placeholder="http://macbook.local:8009 (blank to disable)" value="${esc(rt.kevUrl || kev?.base_url || "")}">
          <input type="text" id="rt-kev-model" style="max-width:160px" placeholder="kev-latest" value="${esc(rt.kevModel || kev?.model || "kev-latest")}">
          <button class="primary" id="rt-kev-save" ${rt.pending ? "disabled" : ""}>Save</button>
        </div>
      </div>` : ""}
      ${rt.loadError ? `<p class="small bad">Could not refresh: ${esc(rt.loadError)}</p>` : ""}`;
    if (!s.supported) {
      return `${err}${head}<p class="small bad">Live control only works when the advisor runs inside this Home Assistant (not in remote mode).</p></div>`;
    }
    const st = s.stats;
    if (!st) return `${err}${head}<p class="small">Starting up: the decision model is not loaded yet.</p></div>`;
    const busy = !!(rt.pending || s.busy);
    const now = Date.now() / 1000;
    const modes = s.home_modes || ["auto", "awake", "sleep", "away", "guest", "movie", "vacation"];
    const curMode = s.home_mode || "auto";
    const modeBar = `<div class="rtrow" style="flex-wrap:wrap;margin-top:8px"><span class="small"><b>Home mode:</b></span>
      <div class="seg">${modes.map((m) => `<button class="${curMode === m ? "on" : ""}" data-rthomemode="${esc(m)}" ${busy ? "disabled" : ""}>${esc(m)}</button>`).join("")}</div></div>`;

    const ctrlDomains = s.controlled_domains || [];
    const liveDomains = new Set(s.live_domains || ["light"]);
    const domainBar = ctrlDomains.length ? `<div class="rtrow" style="flex-wrap:wrap;margin-top:6px"><span class="small"><b>Live domains:</b></span>
      ${ctrlDomains.map((dom) => {
        const isLive = liveDomains.has(dom);
        return `<button class="chip ${isLive ? "rt-acted" : "rt-shadow"}" data-rtdomain="${esc(dom)}" ${busy ? "disabled" : ""} title="Click to toggle ${esc(dom)} between live and shadow-only">${esc(dom)}: ${isLive ? "live" : "shadow"}</button>`;
      }).join(" ")}</div>` : "";

    const activeIntents = Object.entries(s.intents || {}).filter(([, until]) => until > now);
    const intentChips = activeIntents.map(([k, until]) =>
      `<span class="chip rt-shadow">${esc(k)} (${Math.max(1, Math.ceil((until - now) / 60))}m) <button class="link" data-rtclearintent="${esc(k)}" title="Clear">✕</button></span>`
    ).join(" ");
    const intentBar = `<div class="rtrow" style="flex-wrap:wrap;margin-top:6px"><span class="small"><b>Temporary intents:</b></span>
      ${intentChips || `<span class="small">none</span>`}
      <button class="ghost" data-rtquickintent="guests" data-minutes="180" ${busy ? "disabled" : ""}>+ Guests (3h)</button>
      <button class="ghost" data-rtquickintent="quiet" data-minutes="120" ${busy ? "disabled" : ""}>+ Quiet (2h)</button>
    </div>`;

    const skipped = Object.entries(st.skipped || {}).map(([k, n]) => `${k} ${n}`).join(", ");
    const history = s.history || [];
    const rollbackDrawer = history.length ? `<details data-open="rt-hist" ${this._open["rt-hist"] ? "open" : ""}><summary class="small">Graph history & rollback (${history.length})</summary>
      <ul class="rtlist">${history.slice().reverse().map((h) => `<li class="rtrow"><span class="small">v${esc(h.version)} · ${esc(h.source)} · ${ago(h.ts)}</span>
        <button class="ghost" data-rtrollback="${esc(h.version)}" ${busy ? "disabled" : ""}>Restore v${esc(h.version)}</button></li>`).join("")}</ul></details>` : "";
    const arch = s.archive;
    const archBit = arch ? ` · archive: ${arch.outcomes ?? 0} outcomes, ${arch.attr_events ?? 0} attrs` : "";
    const softBit = s.soft_off_s ? ` · soft-off ${s.soft_off_s}s` : "";
    const stats = gemini ? `<p class="small">${st.acted ?? 0} acted${st.shadow ? ` · ${st.shadow} shadow` : ""} · today: ${g.requests_today ?? 0} requests, ${(g.tokens_today ?? 0).toLocaleString()} tokens (about $${(g.cost_today_usd ?? 0).toFixed(2)} on the paid tier)
      ${st.breakers ? ` · <span class="bad">${st.breakers} breaker(s) tripped</span>` : ""}</p>${modeBar}${domainBar}${intentBar}` : `<p class="small">${st.acted ?? 0} acted${st.shadow ? ` · ${st.shadow} shadow` : ""} · ${st.evaluations ?? 0} evals
      · p95 ${st.p95_ms != null ? `${st.p95_ms} ms` : "—"} · graph: ${esc(s.graph_source || st.graph_source || "?")} v${esc(s.graph_version ?? st.graph_version ?? "?")}${softBit}${archBit}
      ${st.breakers ? ` · <span class="bad">${st.breakers} breaker(s) tripped</span>` : ""}
      ${skipped ? `<span title="${esc(skipped)}"> · ${Object.values(st.skipped).reduce((a, b) => a + b, 0)} skipped</span>` : ""}</p>${modeBar}${domainBar}${intentBar}${rollbackDrawer}`;

    const notes = (s.notes || []).map((n) => `<li>${esc(n)}</li>`).join("");
    const holds = Object.entries(s.holds || {}).map(([e, until]) => `<li class="rtrow"><span>${esc(this._rtName(e))}</span>
      <span class="small">left alone for ${Math.max(1, Math.ceil((until - now) / 60))} more min</span>
      <button class="ghost" data-rthold="${esc(e)}" ${rt.pending ? "disabled" : ""}>Resume</button></li>`).join("");
    const takeovers = (s.takeovers || []).map((t) => `<li class="rtrow"><span><b>${esc(t.alias || t.automation)}</b> <span class="small">(AI took over ${(t.targets || []).length} target(s))</span></span>
      <button class="ghost" data-rtrevert="${esc(t.automation)}" ${busy ? "disabled" : ""}>Revert to automation</button></li>`).join("");
    const yamlBox = rt.exportedYaml ? `<div class="rtbox"><p class="small"><b>Exported static HA automation YAML</b></p><pre>${esc(rt.exportedYaml)}</pre></div>` : "";
    const catalogBox = rt.exportedCatalog ? `<div class="rtbox"><div class="rtrow" style="margin:0"><span class="small"><b>Real-home catalog ready</b> (${(rt.exportedCatalog.areas || []).length} areas, ${Object.keys(rt.exportedCatalog.entities || {}).length} entities)</span>
      <button class="primary" id="rt-download-catalog" style="margin-left:auto">Download catalog.json</button></div></div>` : "";
    const controls = `<div class="card">
      <div class="rtrow" style="margin:0 0 8px"><h3 class="rttitle">Rooms & controlled devices</h3>
        ${gemini ? "" : `<button class="ghost" data-rt="scoreboard" ${busy ? "disabled" : ""} title="Refresh Kev agreement & graduation scoreboard">Refresh scoreboard</button>`}
        <button class="ghost" id="rt-takeover-toggle" ${busy ? "disabled" : ""}>${rt.takeoverOpen ? "Close takeover picker" : "Take over an automation"}</button>
      </div>
      ${this._rtTakeoverPicker(busy)}
      ${this._rtRooms(s, busy)}
      ${yamlBox}
      ${notes && !gemini ? `<details data-open="rt-notes" ${this._open["rt-notes"] ? "open" : ""}><summary class="small">What isn't covered, and why (${(s.notes || []).length})</summary><ul class="small">${notes}</ul></details>` : ""}
      ${holds ? `<p class="small"><b>Leaving these alone</b> (manual hold or override back-off)</p><ul class="rtlist">${holds}</ul>` : ""}
      ${takeovers ? `<p class="small"><b>Automations handed to AI</b></p><ul class="rtlist">${takeovers}</ul>` : ""}
    </div>`;

    const recs = s.records || [];
    const recent = `<div class="card"><h3>Recent decisions</h3>
      ${recs.length ? recs.map((r) => this._rtRecord(r, busy)).join("") : `<p class="small">No decisions yet. They appear here as sensors change.</p>`}
    </div>`;

    if (gemini) return `${err}${info}${head}${stats}</div>${this._rtWishes(g, busy)}${controls}${this._rtHandoffs(g)}${recent}`;

    const areaOpts = (s.areas || []).map((a) => `<option value="${esc(a.id)}" ${rt.area === a.id ? "selected" : ""}>${esc(a.name || a.id)}</option>`).join("");
    const teach = `<div class="card fixcard"><h3>Teach it</h3>
      <p class="small">Say what you want in plain words. The AI compiles safe rule templates, replays them against your history, and holds the diff until you apply.</p>
      ${areaOpts ? `<select id="rt-area"><option value="">Whole home (auto-detect room)</option>${areaOpts}</select>` : ""}
      <textarea id="rt-request" class="problem" placeholder="e.g. Keep the hallway dim after 11 pm. / Close the living room blinds when it's sunny and hot. / Don't turn on bedroom lights during sleep mode.">${esc(rt.request)}</textarea>
      <div class="actions">
        <button class="primary" id="rt-propose" ${busy || !rt.request.trim() ? "disabled" : ""}>${rt.pending === "propose" || s.busy === "asking the AI" ? `<span class="spin"></span> The AI is thinking… (1–3 min)` : "Ask the AI"}</button>
      </div>
      ${rt.result ? `<div class="error">${esc(rt.result)}</div>` : ""}
      ${this._rtProposal(s.proposal, busy)}
      ${this._rtTrain(s)}
      ${catalogBox}
      <div class="actions">
        <button id="rt-train" ${busy ? "disabled" : ""}>${rt.pending === "train" || s.busy === "training" ? `<span class="spin"></span> Learning…` : "Learn from history"}</button>
        <button class="ghost" data-rt="export_catalog" ${busy ? "disabled" : ""}>Export catalog JSON</button>
        <button class="ghost" data-rt="export_kev" ${busy ? "disabled" : ""}>Export Kev JSONL</button>
        <button class="danger" data-rt="reset" ${busy ? "disabled" : ""}>Reset to defaults</button>
      </div>
    </div>`;
    return `${err}${info}${head}${stats}</div>${controls}${recent}${teach}`;
  }

  _rtBind(root) {
    root.querySelectorAll("[data-rtbrain]").forEach((b) => b.addEventListener("click", () => {
      const brain = b.dataset.rtbrain;
      if (brain === this._rt.status?.brain) return;
      if (brain === "gemini" && !this._rt.status?.gemini?.has_key) { this._rt.gemWanted = this._rt.gemOpen = true; this._render(true); return; }
      if (brain === "gemini" && !confirm("Let Gemini decide? The live state of a room (device names, what is on, who-is-where as occupied or empty) is sent to Google whenever something happens there.")) return;
      this._rtControl("set_brain", { brain });
    }));
    root.getElementById("rt-gem-toggle")?.addEventListener("click", () => {
      const open = this._rt.gemOpen || this._rt.gemWanted;
      this._rt.gemOpen = !open; this._rt.gemWanted = false; this._render(true);
    });
    root.getElementById("rt-gem-key")?.addEventListener("input", (e) => { this._rt.gemKey = e.target.value; });
    root.getElementById("rt-gem-save")?.addEventListener("click", () => {
      const key = this._rt.gemKey.trim();
      if (key) this._rtControl("configure_gemini", { api_key: key });
    });
    root.getElementById("rt-gem-remove")?.addEventListener("click", () => this._rtControl("configure_gemini", { api_key: "" }));
    root.getElementById("rt-gem-conf")?.addEventListener("change", (e) => this._rtControl("configure_gemini", { min_confidence: Number(e.target.value) }));
    root.getElementById("rt-gem-writer")?.addEventListener("click", () => this._rtControl("configure_gemini", { write_fallback: this._rt.status?.gemini?.write_fallback === false }));
    root.getElementById("rt-gem-fallback")?.addEventListener("click", () => this._rtControl("configure_gemini", { fallback_local: !this._rt.status?.gemini?.fallback_local }));
    const wishes = root.getElementById("rt-notes");
    wishes?.addEventListener("input", () => {
      this._rt.notes = wishes.value;
      const save = root.getElementById("rt-notes-save");
      if (save) save.disabled = !!this._rt.pending || wishes.value === (this._rt.status?.gemini?.notes ?? "");
    });
    wishes?.addEventListener("blur", () => { if (this._deferred) setTimeout(() => this._render(), 0); });
    root.getElementById("rt-notes-save")?.addEventListener("click", () => this._rtControl("configure_gemini", { notes: this._rt.notes ?? "" }));
    root.querySelectorAll("[data-rtreview]").forEach((b) => b.addEventListener("click", () => { this._tab = "pending"; this._render(true); }));
    root.getElementById("rt-enable")?.addEventListener("click", () => this._rtControl(this._rt.status?.enabled ? "disable" : "enable"));
    root.getElementById("rt-shadow")?.addEventListener("click", () => this._rtControl(this._rt.status?.shadow ? "shadow_off" : "shadow_on"));
    root.getElementById("rt-train")?.addEventListener("click", () => this._rtControl("train"));
    root.getElementById("rt-kev-toggle")?.addEventListener("click", () => { this._rt.kevOpen = !this._rt.kevOpen; this._render(true); });
    root.getElementById("rt-kev-url")?.addEventListener("input", (e) => { this._rt.kevUrl = e.target.value; });
    root.getElementById("rt-kev-model")?.addEventListener("input", (e) => { this._rt.kevModel = e.target.value; });
    root.getElementById("rt-kev-save")?.addEventListener("click", () => {
      const url = (root.getElementById("rt-kev-url")?.value || "").trim() || null;
      const model = (root.getElementById("rt-kev-model")?.value || "").trim() || "kev-latest";
      this._rtControl("configure_kev", { url, model });
    });
    root.querySelectorAll("[data-rt]").forEach((b) => b.addEventListener("click", () => this._rtControl(b.dataset.rt)));
    root.querySelectorAll("[data-rthold]").forEach((b) => b.addEventListener("click", () => this._rtControl("clear_hold", { entity_id: b.dataset.rthold })));
    root.querySelectorAll("[data-rtroom]").forEach((b) => b.addEventListener("click", () => this._rtControl("set_room_mode", { area_id: b.dataset.rtroom, mode: b.dataset.mode })));
    root.querySelectorAll("[data-rthomemode]").forEach((b) => b.addEventListener("click", () => this._rtControl("set_home_mode", { mode: b.dataset.rthomemode })));
    root.querySelectorAll("[data-rtdomain]").forEach((b) => b.addEventListener("click", () => {
      const dom = b.dataset.rtdomain;
      const cur = new Set(this._rt.status?.live_domains || ["light"]);
      if (cur.has(dom)) cur.delete(dom); else cur.add(dom);
      this._rtControl("set_live_domains", { domains: Array.from(cur) });
    }));
    root.querySelectorAll("[data-rtstage]").forEach((sel) => sel.addEventListener("change", () => this._rtControl("set_stage", { root: sel.dataset.rtstage, stage: Number(sel.value) })));
    root.querySelectorAll("[data-rtgradroot]").forEach((b) => b.addEventListener("click", () => this._rtControl("set_stage", { root: b.dataset.rtgradroot, stage: Number(b.dataset.stage) })));
    root.querySelectorAll("[data-rtgradroom]").forEach((b) => b.addEventListener("click", async () => {
      const aid = b.dataset.rtgradroom;
      const stg = Number(b.dataset.stage);
      const targets = (this._rt.status?.roots || []).filter((r) => r.area_id === aid).map((r) => r.id);
      for (const rid of targets) await this._rtControl("set_stage", { root: rid, stage: stg });
    }));
    root.getElementById("rt-takeover-toggle")?.addEventListener("click", () => {
      this._rt.takeoverOpen = !this._rt.takeoverOpen;
      this._render(true);
      if (this._rt.takeoverOpen && this._rt.candidates === null) this._rtControl("takeover_candidates");
    });
    root.querySelectorAll("[data-rtpreview]").forEach((b) => b.addEventListener("click", () => this._rtControl("takeover_preview", { automation: b.dataset.rtpreview })));
    root.querySelectorAll("[data-rttakeover]").forEach((b) => b.addEventListener("click", () => this._rtControl("takeover", { automation: b.dataset.rttakeover })));
    root.getElementById("rt-download-catalog")?.addEventListener("click", () => {
      if (!this._rt.exportedCatalog) return;
      const blob = new Blob([JSON.stringify(this._rt.exportedCatalog, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = "automation_advisor_catalog.json"; a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    root.querySelectorAll("[data-rtyaml]").forEach((b) => b.addEventListener("click", () => this._rtControl("export_yaml", { root: b.dataset.rtyaml })));
    root.querySelectorAll("[data-rtrollback]").forEach((b) => b.addEventListener("click", () => this._rtControl("rollback", { version: Number(b.dataset.rtrollback) })));
    root.querySelectorAll("[data-rtquickintent]").forEach((b) => b.addEventListener("click", () => this._rtControl("set_intent", { key: b.dataset.rtquickintent, minutes: Number(b.dataset.minutes || 60) })));
    root.querySelectorAll("[data-rtclearintent]").forEach((b) => b.addEventListener("click", () => this._rtControl("clear_intent", { key: b.dataset.rtclearintent })));
    root.querySelectorAll("[data-rtrevert]").forEach((b) => b.addEventListener("click", () => this._rtControl("revert_takeover", { automation: b.dataset.rtrevert })));
    root.querySelectorAll("[data-rtwrong]").forEach((b) => b.addEventListener("click", () => this._rtControl("feedback_wrong", { root: b.dataset.rtwrong, target: b.dataset.target, ts: Number(b.dataset.ts), auto_heal: false })));
    root.querySelectorAll("[data-rtheal]").forEach((b) => b.addEventListener("click", () => this._rtControl("feedback_wrong", { root: b.dataset.rtheal, target: b.dataset.target, ts: Number(b.dataset.ts), auto_heal: true })));
    root.querySelectorAll("[data-rtrec]").forEach((b) => b.addEventListener("click", () => {
      const k = b.dataset.rtrec;
      this._rt.openRec[k] = !this._rt.openRec[k];
      this._render(true);
    }));
    root.querySelectorAll("details[data-open]").forEach((d) => d.addEventListener("toggle", () => { this._open[d.dataset.open] = d.open; }));
    root.getElementById("rt-area")?.addEventListener("change", (e) => { this._rt.area = e.target.value; });
    const req = root.getElementById("rt-request");
    req?.addEventListener("input", () => {
      this._rt.request = req.value;
      const go = root.getElementById("rt-propose");
      if (go) go.disabled = !!(this._rt.pending || this._rt.status?.busy) || !req.value.trim();
    });
    req?.addEventListener("blur", () => { if (this._deferred) setTimeout(() => this._render(), 0); });
    root.getElementById("rt-propose")?.addEventListener("click", () => {
      const text = this._rt.request.trim();
      if (text) this._rtControl("propose", { request: text, use_dsl: true, ...(this._rt.area ? { area_id: this._rt.area } : {}) });
    });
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
        button.switch { flex:0 0 auto; width:40px; height:22px; padding:0; border:none; border-radius:11px; position:relative; background: var(--divider-color); }
        button.switch::after { content:""; position:absolute; top:3px; left:3px; width:16px; height:16px; border-radius:50%; background: var(--card-background-color, #fff); transition: left .15s; }
        button.switch.on { background: var(--primary-color); }
        button.switch.on::after { left:21px; }
        .rtrow { display:flex; align-items:center; gap:12px; margin:6px 0; }
        h3.rttitle { margin:0; flex:1; }
        .rtlist { list-style:none; padding:0; margin:6px 0; }
        .rtlist li { margin:4px 0; }
        .rtlist li.rtrow button { margin-left:auto; }
        details summary { cursor:pointer; margin:6px 0; }
        .rtbox { margin-top:12px; padding:10px 12px; border-radius:8px; background: var(--secondary-background-color); }
        .rtbox.proposal { border-left:3px solid var(--primary-color); }
        .rtbox ul { margin:4px 0; padding-left:20px; }
        .rtrec { border-top:1px solid var(--divider-color); }
        .rtrec:first-of-type { border-top:none; }
        button.rtrec-head { display:flex; flex-wrap:wrap; align-items:center; gap:4px 10px; width:100%; text-align:left; border:none; border-radius:0; padding:8px 2px; }
        .rttime { font-variant-numeric: tabular-nums; }
        .rtname { font-weight:500; }
        .rtact { flex:1; min-width:120px; color: var(--primary-text-color); }
        .rtmeta { white-space:nowrap; }
        .rttrace { padding:2px 4px 10px 14px; font-size:13px; }
        .tstep { margin:2px 0; }
        .chip.rt-acted { background: rgba(67,160,71,.2); }
        .chip.rt-shadow { background: rgba(3,169,244,.18); }
        .chip.rt-planned { background: rgba(126,87,194,.2); }
        .chip.rt-skip { background: rgba(255,152,0,.18); }
        .rtroom { border:1px solid var(--divider-color); border-radius:10px; padding:10px 12px; margin:10px 0; }
        .rtroom-head { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-bottom:6px; }
        .rtpills { display:flex; flex-wrap:wrap; gap:4px; }
        .seg { display:inline-flex; border:1px solid var(--divider-color); border-radius:16px; overflow:hidden; margin-left:auto; }
        .seg button { border:none; border-radius:0; padding:4px 10px; font-size:12px; color: var(--secondary-text-color); }
        .seg button.on { background: var(--primary-color); color: var(--text-primary-color, #fff); }
        .rtdev { display:flex; flex-wrap:wrap; align-items:center; gap:8px; padding:6px 0; border-top:1px solid var(--divider-color); }
        .rtdev:first-child { border-top:none; }
        .rtdev-main { flex:1; min-width:180px; }
        .rtdev-ctrls { display:flex; align-items:center; gap:6px; }
        select.rtstage { font:inherit; font-size:12px; padding:4px 8px; border-radius:12px; border:1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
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
            ${this._rt.available !== false || this._tab === "live" ? `<button id="tab-live" role="tab" aria-selected="${this._tab === "live" ? "true" : "false"}" aria-controls="tab-panel" data-tab="live" class="${this._tab === "live" ? "on" : ""}">Live control${this._rt.status?.enabled ? (this._rt.status.shadow ? " (shadow)" : " (on)") : ""}</button>` : ""}
          </div>
          ${this._tab === "live" ? "" : `<div class="filter-bar">
            <input id="filter-query" type="search" placeholder="Filter suggestions…" value="${esc(this._filter.query)}" aria-label="Filter suggestions">
            <select id="filter-cat" aria-label="Filter by category">${catOptions}</select>
          </div>`}
        </div>
        <div id="tab-panel" role="tabpanel" aria-labelledby="tab-${this._tab}">
          ${this._tab === "live" ? this._rtSection() : this._cardsHtml()}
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
    this._rtBind(root);
  }
}

customElements.define("automation-advisor-panel", AutomationAdvisorPanel);
