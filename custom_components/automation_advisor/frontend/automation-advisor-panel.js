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

// What an AI can be used for: [job, title, what it does, on a chip, after a change, "use it for"].
const AI_JOBS = [
  ["llm", "Writes automations", "Studies your history, suggests automations, sets up and fixes them on request.",
    "writes automations", "Automations are written by", "writing automations"],
  ["backup", "Backup writer", "Writes the automation live control asks for when the first AI is off or fails.",
    "backup writer", "Backup writer:", "backup writer"],
  ["decision", "Runs live control", "Decides what the devices do when something happens in a room.",
    "runs live control", "Live control is decided by", "live control"],
  ["decision_backup", "Backup for live control", "Decides when the one above does not answer. What that one decided before in the same situation comes first.",
    "backup for live control", "Backup for live control:", "backup for live control"],
];
const DECIDES = ["decision", "decision_backup"];

// How a decision ended: what the chip says and its colour.
const RT_STATUS = {
  acted: ["Done", "acted"],
  shadow: ["Would do", "shadow"],
  planned: ["Planned", "planned"],
  abstained: ["No change", ""],
  "skipped:hold": ["Left alone", ""],
  "skipped:rate": ["Too soon", ""],
  "skipped:error": ["Failed", "error"],
  "skipped:unsafe": ["Not allowed", "skip"],
  "skipped:flap": ["Held back", "skip"],
  "skipped:unknown_state": ["Not reachable", "skip"],
  "skipped:override": ["Undone by someone", "skip"],
};

const DOMAIN_LABEL = {
  light: "Lights", cover: "Blinds & covers", fan: "Fans", climate: "Heating & cooling",
  media_player: "TV & media", switch: "Plugs & switches",
};

// [what the panel says, room mode, device mode]
const MODES = [["Acts", "auto", "live"], ["Shadow", "shadow", "shadow"], ["Paused", "paused", "paused"]];

// Live control commands that take a while: only these grey out the buttons.
const RT_SLOW = new Set(["propose", "apply_proposal", "train", "reset", "takeover_candidates", "takeover_preview", "takeover",
  "revert_takeover"]);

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

/** 14:05, for something later today. */
function at(ts) {
  return new Date(ts * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function clock(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? t : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${t}`;
}

const STYLE = `
:host { display:block; background: var(--primary-background-color); min-height:100vh; color: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
* { box-sizing: border-box; }
.toolbar { display:flex; align-items:center; gap:8px; min-height:56px; padding:4px 12px; background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff); }
main { max-width: 900px; margin: 0 auto; padding: 16px; }
.pill { display:inline-flex; white-space:nowrap; align-items:center; gap:5px; font-size:12px; padding:4px 10px; border-radius:14px; background: var(--secondary-background-color); color: var(--primary-text-color); border:1px solid var(--divider-color); }
.pill.local { border-color: rgba(67,160,71,.45); background: rgba(67,160,71,.12); }
.pill.cloud { border-color: rgba(3,169,244,.45); background: rgba(3,169,244,.12); }
.pill.privacy { border-color: rgba(156,39,176,.4); background: rgba(156,39,176,.1); }
.pill.warn { border-color: rgba(255,152,0,.5); background: rgba(255,152,0,.14); }
.tabs button.on { color: var(--primary-color); border-bottom-color: var(--primary-color); font-weight:500; }
.card { background: var(--card-background-color); border-radius: var(--ha-card-border-radius, 12px); border: 1px solid var(--divider-color); padding:16px; margin-bottom:12px; }
.head { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
.chip { white-space:nowrap; font-size:12px; padding:2px 8px; border-radius:10px; background: var(--secondary-background-color); }
.chip.review { background: rgba(255,152,0,.18); }
.health { font-size:12px; padding:2px 8px; border-radius:10px; font-weight:500; }
.health.ok { background: rgba(67,160,71,.16); color: var(--success-color, #2e7d32); }
.health.bad { background: rgba(219,68,55,.16); color: var(--error-color); }
.health.warn { background: rgba(255,152,0,.18); color: var(--warning-color, #e65100); }
.health.monitoring { background: rgba(3,169,244,.14); color: var(--info-color, var(--primary-color)); }
.pct { font-size:12px; color: var(--secondary-text-color); white-space:nowrap; }
p { margin:6px 0; line-height:1.45; }
.small { font-size:13px; color: var(--secondary-text-color); }
pre { background: var(--secondary-background-color); padding:10px; border-radius:8px; overflow-x:auto; font-size:12px; }
.actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }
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
.fixcard select, textarea.problem { width:100%; margin-top:8px; }
textarea.problem { min-height:70px; resize: vertical; }
.card.highlight { border-color: var(--primary-color); box-shadow: 0 0 0 2px var(--primary-color) inset; }
.applyask { margin-top:10px; }
.edited { color: var(--primary-color); }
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
.result ul { margin:4px 0 8px; padding-left:20px; }
.result li { margin:2px 0; }
.rtrow { display:flex; align-items:center; gap:12px; margin:6px 0; }
h3.rttitle { margin:0; flex:1; }
.rtlist { list-style:none; padding:0; margin:6px 0; }
.rtlist li { margin:4px 0; }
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
.rtdev { display:flex; flex-wrap:wrap; align-items:center; gap:8px; padding:6px 0; border-top:1px solid var(--divider-color); }
.rtdev:first-child { border-top:none; }
.rtdev-main { flex:1; min-width:180px; }
.rtdev-main > b { font-weight:500; }
.rtdev-main .toggle { min-height:26px; font-size:12px; padding:1px 10px; }
.rtdev-ctrls { display:flex; align-items:center; gap:6px; }
.aijob { display:flex; flex-wrap:wrap; align-items:center; gap:6px 16px; padding:8px 0; border-top:1px solid var(--divider-color); }
.aijob:first-child { border-top:none; }
.aijob-text { flex:1 1 260px; }
.aijob-pick { display:flex; align-items:center; gap:8px; flex:0 1 auto; max-width:100%; }
.aijob-pick select { max-width:260px; min-width:0; }
.aifield { display:flex; flex-direction:column; gap:3px; margin:8px 0; }
.aifield input, .aifield select { width:100%; min-width:0; font:inherit; font-size:14px; padding:8px; border-radius:8px; border:1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
#ai-form label.small { display:inline-flex; align-items:center; gap:6px; }
.good { color: var(--success-color, #43a047); }
button.close { position:absolute; top:6px; right:6px; border:none; padding:4px 8px; color: var(--secondary-text-color); }
.icon-btn.on-pos { border-color: var(--success-color, #43a047); background: rgba(67,160,71,.14); }
.icon-btn.on-neg { border-color: var(--error-color); background: rgba(219,68,55,.12); }
.fb-reasons { display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-top:6px; }
.hist-details { margin-top:8px; }
.hist-details summary { cursor:pointer; }
.hist-list { margin:4px 0 0; padding-left:18px; }
button { font: inherit; font-size:14px; min-height:36px; border-radius:18px; padding:6px 16px; border:1px solid var(--divider-color); background:none; color: var(--primary-text-color); cursor:pointer; }
button:hover:not([disabled]):not(.primary):not(.switch) { background: var(--secondary-background-color); }
button.link, button.link:hover:not([disabled]) { border:none; background:none; padding:0; min-height:0; color: var(--primary-color); font-size:13px; border-radius:4px; }
button.link:hover { text-decoration: underline; }
button.danger-link { color: var(--error-color); }
:is(button, select, input, textarea, summary, a):focus-visible { outline:2px solid var(--primary-color); outline-offset:2px; }
select, textarea.problem, .filter-bar input { font: inherit; font-size:14px; padding:7px 10px; border-radius:8px; border:1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); max-width:100%; }
label { cursor:pointer; }
h2 { margin:0 0 6px; font-size:17px; font-weight:500; line-height:1.3; }
h3 { margin:0; font-size:15px; font-weight:600; }
.card > h3 { margin-top:14px; }
.head + h2 { margin-top:10px; }
.title { font-size:20px; font-weight:500; margin:0; }
.push { margin-left:auto; }
.tabs { display:flex; gap:4px; border-bottom:1px solid var(--divider-color); margin-bottom:16px; }
.tabs button { border:none; border-bottom:2px solid transparent; border-radius:0; color: var(--secondary-text-color); min-height:44px; padding:8px 14px; font-size:15px; white-space:nowrap; }
.tabs button.on { color: var(--primary-color); border-bottom-color: var(--primary-color); font-weight:500; }
.count { font-size:12px; font-weight:400; padding:1px 7px; border-radius:10px; background: var(--secondary-background-color); color: var(--primary-text-color); }
.count.on { background: rgba(67,160,71,.22); }
.count.shadow { background: rgba(3,169,244,.2); }
.status { display:flex; flex-wrap:wrap; align-items:center; gap:6px 10px; color: var(--secondary-text-color); font-size:14px; min-height:28px; }
.sub-row { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; margin:16px 0 12px; }
.filter-bar { display:flex; gap:8px; flex-wrap:wrap; }
.seg { display:inline-flex; border:1px solid var(--divider-color); border-radius:18px; overflow:hidden; }
.rtroom-head .seg { margin-left:auto; }
.seg button { border:none; border-radius:0; padding:4px 12px; min-height:32px; font-size:13px; color: var(--secondary-text-color); }
.seg button.on, .seg button.on:hover:not([disabled]) { background: var(--primary-color); color: var(--text-primary-color, #fff); }
.seg button:focus-visible { outline-offset:-3px; }
.toggle { font-size:13px; min-height:32px; padding:3px 12px; }
.toggle[aria-pressed="true"], .toggle[aria-pressed="true"]:hover:not([disabled]) { background: rgba(67,160,71,.18); border-color: rgba(67,160,71,.5); }
.chips { display:flex; flex-wrap:wrap; gap:6px; }
.rtset { display:flex; flex-wrap:wrap; align-items:center; gap:6px 12px; margin:10px 0; font-size:14px; }
.rtset > :first-child { flex:0 0 96px; color: var(--secondary-text-color); }
.rtset > .chips { flex:1 1 220px; }
.chip.rt-error { background: rgba(219,68,55,.18); }
.rtlist li.rtrow button { margin-left:auto; }
.card-foot { display:flex; flex-wrap:wrap; align-items:center; gap:8px 18px; margin-top:12px; padding-top:10px; border-top:1px solid var(--divider-color); }
.fb-row { display:inline-flex; align-items:center; gap:6px; margin-left:auto; }
.icon-btn { padding:3px 10px; min-height:32px; }
.chip-btn { font-size:13px; padding:3px 12px; min-height:32px; }
.page-foot { text-align:center; margin:20px 0 8px; }
.result button.primary { margin:6px 0 2px; }
button.switch { flex:0 0 auto; width:40px; height:22px; min-height:0; padding:0; border:none; border-radius:11px; position:relative; background: var(--divider-color); }
button.switch::after { content:""; position:absolute; top:3px; left:3px; width:16px; height:16px; border-radius:50%; background: var(--card-background-color, #fff); transition: left .15s; }
button.switch.on { background: var(--primary-color); }
button.switch.on::after { left:21px; }
#toasts { position:fixed; left:0; right:0; bottom:16px; display:flex; justify-content:center; pointer-events:none; z-index:5; padding:0 12px; }
.toast { pointer-events:auto; display:flex; align-items:center; gap:10px; max-width:640px; padding:8px 8px 8px 16px; border-radius:10px; font-size:14px;
  background: var(--primary-text-color); color: var(--primary-background-color); box-shadow:0 4px 16px rgba(0,0,0,.35); }
.toast-error { background: var(--error-color, #db4437); color:#fff; }
.toast button, .toast button:hover:not([disabled]) { border:none; background:none; color:inherit; padding:4px 10px; }
@media (pointer: coarse) {
  button, select, .filter-bar input, .seg button, .toggle, .chip-btn, .icon-btn { min-height:44px; }
  button.link, button.link:hover:not([disabled]) { min-height:32px; }
  button.switch { min-height:0; }
  button.switch::before { content:""; position:absolute; inset:-11px -4px; }
  select, input, textarea { font-size:16px !important; }  /* below 16px iPhones zoom in */
}
@media (prefers-reduced-motion: reduce) { * { animation-duration:4s !important; transition:none !important; } }
@media (max-width: 600px) {
  main { padding:8px 12px 72px; }
  .card { padding:14px; }
  .replay-compare { grid-template-columns: 1fr; }
  .tabs button { flex:1 1 auto; padding:8px 6px; font-size:14px; }
  .filter-bar, .filter-bar input, .filter-bar select { flex:1 1 100%; min-width:0; width:100%; }
  .ask button { width:100%; }
  .rtset > :first-child { flex-basis:100%; }
  .rtdev-main { min-width:130px; }
}
`;

class AutomationAdvisorPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    // A picked option or ticked box differs from the HTML it came from: draw that block again next time.
    this.shadowRoot.addEventListener("change", (e) => { const b = e.target.closest("[data-key]"); if (b) b._html = null; }, true);
    // A redraw that had to wait while someone was typing. The delay lets the click that took the
    // focus away land on its button first.
    this.shadowRoot.addEventListener("focusout", () => { if (this._deferred) setTimeout(() => { if (this._deferred) this._render(); }, 300); });
    this._listAt = 0;
    for (const type of ["pointerdown", "keydown", "focusin"]) {
      this.shadowRoot.addEventListener(type, (e) => { if (e.target.matches?.("select")) this._listAt = Date.now(); });
    }
    this.shadowRoot.addEventListener("change", (e) => { if (e.target.matches?.("select")) this._listAt = 0; }, true);
    this._tab = "pending";  // pending, accepted, dismissed (all under Suggestions), live, ai
    this._data = null;
    this._busy = {};
    this._loadError = null;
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
    this._cancelling = false;
    this._fix = { open: false, list: null, automation: "", problem: "", busy: false, error: null, done: null };
    this._applyAsk = {};
    this._build = { open: false, devices: null, device: "", request: "", busy: false, error: null, notes: null };
    // Live control (real-time AI). `available` stays null until the first status call answers.
    this._rt = {
      settingsOpen: false, notes: null,
      status: null, available: null, pending: null, request: "", area: "",
      result: null, exportedYaml: null, openRec: {}, showAll: false,
      takeoverOpen: false, candidates: null, preview: {},
    };
    // Saved AI connections and which one does which job (tab "AI models").
    this._ai = { data: null, loadError: null, busy: null, form: null, tests: {} };
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) {
      this._load();
      this._aiLoad();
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
    return !!d.provider?.configured;
  }

  _subscribe() {
    this._unsub = this._hass.connection.subscribeMessage(() => { this._load(); this._aiLoad(); }, { type: "automation_advisor/subscribe" });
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
    try {
      this._data = await this._hass.callWS({ type: "automation_advisor/list" });
      this._loadError = null;
    } catch (e) {
      this._loadError = e.message || String(e);
    }
    this._render(force);
  }

  /** A short message that is visible wherever the page is scrolled. Errors stay until closed. */
  _toast(text, error = false) {
    const box = this.shadowRoot.getElementById("toasts");
    if (!box || !text) return;
    box.querySelectorAll(".toast").forEach((t) => t.remove());
    const t = document.createElement("div");
    t.className = `toast ${error ? "toast-error" : ""}`;
    t.setAttribute("role", error ? "alert" : "status");
    t.innerHTML = `<span>${esc(text)}</span><button aria-label="Close message">✕</button>`;
    t.querySelector("button").addEventListener("click", () => t.remove());
    box.append(t);
    if (!error) setTimeout(() => t.remove(), 7000);
  }

  _fail(e, prefix = "") {
    this._toast(prefix + (e.message || String(e)), true);
  }

  async _decide(id, action) {
    if (action === "delete" && !confirm("Delete this automation? A copy is kept with this suggestion.")) return;
    if (action === "rollback" && !confirm("Roll back this change? Jarvis will revert what it applied and avoid repeating the same suggestion.")) return;
    this._busy[id] = action;
    this._render();
    try {
      const what = this._items("pending").concat(this._items("dismissed"), this._items("accepted")).find((r) => r.id === id);
      await this._hass.callWS({ type: "automation_advisor/decide", suggestion_id: id, action });
      const said = { dismiss: "Dismissed. You find it under Dismissed.", restore: "Moved back to New.", rollback: "Rolled back." }[action]
        || "Done. You find it under Applied.";
      this._toast(`${what?.suggestion?.title ? `${what.suggestion.title}: ` : ""}${said}`);
    } catch (e) {
      this._fail(e);
    }
    delete this._busy[id];
    await this._load();
  }

  async _feedback(id, rating, reason = null) {
    this._fbBusy[id] = rating;
    this._fbErr[id] = null;
    this._render(true);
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

  // ---------------------------------------------------------------- AI models (saved connections)

  _aiCall(command, extra = {}) {
    return this._hass.callWS({ type: `automation_advisor/connections/${command}`, ...extra });
  }

  async _aiLoad() {
    try {
      this._ai.data = await this._aiCall("list");
      this._ai.loadError = null;
    } catch (e) {
      this._ai.loadError = e.message || String(e);
    }
    this._render();
  }

  /** Run a command that answers with the new list of connections. Returns what went wrong, if anything. */
  async _aiDo(busy, command, extra) {
    const ai = this._ai;
    let error = null;
    ai.busy = busy;
    this._render(true);
    try {
      ai.data = await this._aiCall(command, extra);
    } catch (e) {
      error = e.message || String(e);
    }
    ai.busy = null;
    await Promise.all([this._load(true), this._rtLoad(true)]);
    return error;
  }

  _aiConn(id) {
    return (this._ai.data?.connections || []).find((c) => c.id === id);
  }

  _aiMayDecide(job, name, local) {
    const when = job === "decision" ? "something happens in a room" : "the first model does not answer";
    return local || confirm(`Let ${name} ${job === "decision" ? "run" : "stand in for"} live control? Whenever ${when}, the state of that room (device names, what is on, whether someone is there) is sent to it, outside your home.`);
  }

  async _aiUse(job, id) {
    const conn = this._aiConn(id);
    if (DECIDES.includes(job) && conn && !this._aiMayDecide(job, conn.name, conn.is_local)) { this._render(true); return; }
    const error = await this._aiDo(job, "use", { job, connection_id: id || null });
    const now = conn ? conn.name : id === "local" ? "the built-in local model" : "nobody";
    this._toast(error || `${AI_JOBS.find(([j]) => j === job)[4]} ${now}.`, !!error);
  }

  async _aiTest(id) {
    const t = this._ai.tests;
    t[id] = { busy: true };
    this._render(true);
    try { t[id] = await this._aiCall("test", { connection: { id } }); }
    catch (e) { t[id] = { ok: false, error: e.message || String(e) }; }
    this._render(true);
  }

  _aiSpec(type) {
    return (this._ai.data?.types || []).find((t) => t.type === type);
  }

  _aiEdit(conn) {
    const active = this._ai.data?.active || {};
    if (conn) {
      this._ai.form = { id: conn.id, type: conn.type, name: conn.name, url: conn.url || "", model: conn.model || "", api_key: "",
        ai_task_entity: conn.ai_task_entity || "", num_ctx: conn.num_ctx || 16384, think: !!conn.think, has_key: conn.has_key, use: [] };
      if (conn.type !== "decision_server" && conn.type !== "ha_ai_task") this._aiModels();
    } else {
      this._ai.form = { type: "", name: "", url: "", model: "", api_key: "", ai_task_entity: "", num_ctx: 16384, think: false,
        use: active.llm ? [] : ["llm"] };
    }
    this._render(true);
    this.shadowRoot.getElementById("ai-form")?.scrollIntoView({ block: "nearest" });
  }

  /** What the form holds, as the backend wants it. */
  _aiDraft() {
    const f = this._ai.form;
    const spec = this._aiSpec(f.type) || {};
    const out = { type: f.type, name: f.name.trim(), model: f.model.trim() };
    if (f.id) out.id = f.id;
    if (spec.url !== "no") out.url = f.url.trim();
    if (f.api_key.trim()) out.api_key = f.api_key.trim();
    if (f.type === "ha_ai_task") out.ai_task_entity = f.ai_task_entity || this._ai.data.ai_tasks?.[0]?.id || "";
    if (f.type === "ollama") out.num_ctx = Number(f.num_ctx) || 16384;
    if ((spec.jobs || []).includes("backup") && f.type !== "ha_ai_task") out.think = f.think;
    return out;
  }

  async _aiModels() {
    const f = this._ai.form;
    f.loading = true; f.message = null;
    this._render(true);
    try {
      f.models = await this._aiCall("models", { connection: { ...this._aiDraft(), model: "" } });
      f.typing = false;
      if (!f.models.length) f.message = { ok: false, text: f.type === "decision_server"
        ? "It did not name any decision models. Leave this empty if it has only one, or type the name." : "It did not name any models. Type the name yourself." };
    } catch (e) {
      f.message = { ok: false, text: e.message || String(e) };
    }
    f.loading = false;
    if (this._ai.form === f) this._render(true);
  }

  async _aiTry() {
    const f = this._ai.form;
    f.testing = true; f.message = null;
    this._render(true);
    try {
      const t = await this._aiCall("test", { connection: this._aiDraft(), ...(f.use.some((job) => DECIDES.includes(job)) ? { job: "decision" } : {}) });
      if (t.models?.length) f.models = t.models;
      if (t.suggested && !f.model) f.model = t.suggested;
      f.message = t.ok ? { ok: true, text: t.note ? `It works, but it took ${t.note}.` : `It works (${t.latency_ms} ms).` }
        : { ok: false, text: t.suggested ? `Connected. Pick a model; ${t.suggested} is a good start.` : t.error };
    } catch (e) {
      f.message = { ok: false, text: e.message || String(e) };
    }
    f.testing = false;
    if (this._ai.form === f) this._render(true);
  }

  async _aiSave() {
    const f = this._ai.form;
    f.message = null;
    const error = await this._aiDo("save", "save", { connection: this._aiDraft(), use: f.use.filter((job) => !DECIDES.includes(job)) });
    if (!error) {
      this._ai.form = null;
      if (f.id) delete this._ai.tests[f.id];
      const id = this._ai.data.id;
      for (const job of f.use.filter((j) => DECIDES.includes(j))) await this._aiUse(job, id);  // asks first when it is in the cloud
    } else {
      f.message = { ok: false, text: error };
    }
    this._render(true);
  }

  _aiWhere(local) {
    return local ? `<span class="pill local" title="What is sent stays on your network">🔒 At home</span>`
      : `<span class="pill cloud" title="What is sent leaves your home">☁️ Cloud</span>`;
  }

  _aiOptions(job) {
    const active = this._ai.data?.active?.[job] || "";
    const builtIn = ["local", "Built-in local model"];
    const none = { decision: [builtIn], decision_backup: [["", "No backup"], builtIn], llm: [["", "Nobody (AI off)"]] }[job] || [["", "No backup"]];
    const first = job === "decision_backup" ? this._ai.data?.active?.decision : null;  // cannot be its own backup
    return [...none, ...(this._ai.data?.connections || []).filter((c) => c.jobs.includes(job) && (c.id !== first || c.id === active))
      .map((c) => [c.id, c.model && c.model !== c.name ? `${c.name} · ${c.model}` : c.name])]
      .map(([v, t]) => `<option value="${esc(v)}" ${v === active ? "selected" : ""}>${esc(t)}</option>`).join("");
  }

  _aiSection() {
    const ai = this._ai;
    if (!ai.data) return [["ai", ai.loadError ? `<div class="error">${esc(ai.loadError)}</div>` : `<div class="empty">Loading…</div>`]];
    const { connections, active } = ai.data;
    // the built-in model always answers: it needs no backup
    const rows = AI_JOBS.filter(([job]) => job !== "decision_backup" || active.decision !== "local").map(([job, title, text]) => {
      const conn = this._aiConn(active[job]);
      const builtIn = active[job] === "local";
      const hint = !conn ? "" : job === "decision_backup" && conn.id === active.decision ? "It runs live control itself now, so there is no backup. Pick another one."
        : DECIDES.includes(job) && conn.jobs.includes("llm") ? "A general AI needs seconds per decision and its percentages are its own guess. Try it in Shadow mode first." : "";
      return `<li class="aijob"><div class="aijob-text"><b>${title}</b><div class="small">${text}</div>${hint ? `<p class="small">${hint}</p>` : ""}</div>
        <div class="aijob-pick">${conn || builtIn ? this._aiWhere(builtIn || conn.is_local) : ""}
          <select data-aiuse="${job}" aria-label="${title}" ${ai.busy ? "disabled" : ""}>${this._aiOptions(job)}</select></div></li>`;
    }).join("");
    const names = Object.fromEntries(AI_JOBS.map(([job, , , chip]) => [job, chip]));
    const list = connections.map((c) => {
      const t = ai.tests[c.id];
      const uses = Object.entries(active).filter(([, id]) => id === c.id).map(([job]) => `<span class="chip rt-acted">${names[job]}</span>`).join(" ");
      return `<li class="rtdev"><div class="rtdev-main"><b>${esc(c.name)}</b> ${this._aiWhere(c.is_local)} ${uses}
          <div class="small">${esc([c.label !== c.name ? c.label : "", c.model || c.ai_task_entity, c.url].filter(Boolean).join(" · "))}</div>
          ${t && !t.busy ? `<div class="small ${t.ok ? "good" : "bad"}">${t.ok ? t.note ? `Works, but it took ${esc(t.note)}` : `Works (${esc(t.latency_ms)} ms)` : esc(t.error || "It does not work")}</div>` : ""}</div>
        <div class="rtdev-ctrls">
          <button class="ghost" data-aitest="${esc(c.id)}" ${t?.busy ? "disabled" : ""}>${t?.busy ? `<span class="spin"></span> Testing…` : "Test"}</button>
          <button class="ghost" data-aiedit="${esc(c.id)}">Change</button>
          <button class="ghost danger-text" data-aidelete="${esc(c.id)}" ${ai.busy ? "disabled" : ""}>Delete</button></div></li>`;
    }).join("");
    return [["ai-jobs", `<div class="card"><h2>Who does what</h2><ul class="rtlist">${rows}</ul></div>`],
      ["ai-list", `<div class="card"><div class="rtrow" style="margin:0 0 4px"><h2 class="rttitle">Connections</h2>
        ${ai.form ? "" : `<button class="primary" id="ai-add">Add a connection</button>`}</div>
        ${list ? `<ul class="rtlist">${list}</ul>` : `<p class="small">None yet. Add the AI you want to use: one at home (Ollama, LM Studio), in the cloud (Google, OpenAI, Anthropic), or one that is already in Home Assistant.</p>`}
      </div>`],
      ["ai-form", this._aiFormHtml()]];
  }

  _aiFormHtml() {
    const f = this._ai.form;
    if (!f) return "";
    const types = this._ai.data.types || [];
    const spec = this._aiSpec(f.type);
    const busy = f.loading || f.testing || this._ai.busy;
    const field = (id, label, html) => `<label class="aifield" for="${id}"><span class="small">${label}</span>${html}</label>`;
    const input = (key, extra = "") => `<input id="ai-${key}" data-aifield="${key}" value="${esc(f[key])}" ${extra}>`;
    let body = "";
    if (spec) {
      const tasks = this._ai.data.ai_tasks || [];
      const known = f.models?.length && !f.typing;
      const options = known ? [...new Set([...(f.model ? [f.model] : []), ...f.models])] : [];
      body = `${spec.hint ? `<p class="small">${esc(spec.hint)}</p>` : ""}
        ${f.type === "ha_ai_task" ? field("ai-ai_task_entity", "AI Task", tasks.length
          ? `<select id="ai-ai_task_entity" data-aifield="ai_task_entity">${tasks.map((t) => `<option value="${esc(t.id)}" ${t.id === f.ai_task_entity ? "selected" : ""}>${esc(t.name)}</option>`).join("")}</select>`
          : `<span class="small bad">Home Assistant has no AI Task yet.</span>`) : ""}
        ${spec.url !== "no" ? field("ai-url", spec.url === "required" ? "Address" : "Address (leave empty for the usual one)",
          input("url", `type="url" autocomplete="off" placeholder="${esc(spec.default_url || "http://192.168.1.20:8000")}"`)) : ""}
        ${spec.key !== "no" ? field("ai-api_key", spec.key === "required" ? "API key" : "API key (only if it needs one)",
          input("api_key", `type="password" autocomplete="off" placeholder="${f.has_key ? "Saved. Paste a new key to replace it" : ""}"`)) : ""}
        ${f.type !== "ha_ai_task" ? field("ai-model", spec.model === "optional" ? "Model (optional)" : "Model", `<span class="ask" style="margin:0">
          ${known ? `<select id="ai-model" data-aifield="model">${f.model ? "" : `<option value="">Pick a model…</option>`}${options.map((m) => `<option ${m === f.model ? "selected" : ""}>${esc(m)}</option>`).join("")}</select>
              <button class="ghost" id="ai-typing">Type it</button>`
            : `${input("model", `type="text" autocomplete="off" placeholder="${esc(spec.default_model)}"`)}
              <button class="ghost" id="ai-models" ${busy ? "disabled" : ""}>${f.loading ? `<span class="spin"></span> Loading…` : "Show models"}</button>`}</span>`) : ""}
        ${field("ai-name", "Name (optional)", input("name", `type="text" maxlength="60" placeholder="${esc(spec.label)}"`))}
        ${f.type === "ollama" ? field("ai-num_ctx", "Context size (tokens)", input("num_ctx", `type="number" min="2048" max="131072" step="1024"`)) : ""}
        ${spec.jobs.includes("backup") && f.type !== "ha_ai_task" ? `<label class="small"><input type="checkbox" id="ai-think" ${f.think ? "checked" : ""}> Let it think longer before it answers</label>` : ""}
        ${f.id ? "" : `<div class="rtrow" style="flex-wrap:wrap"><span class="small"><b>Use it for:</b></span>
          ${AI_JOBS.filter(([job]) => spec.jobs.includes(job))
            .map(([job, , , , , text]) => `<label class="small"><input type="checkbox" data-aijob="${job}" ${f.use.includes(job) ? "checked" : ""}> ${text}</label>`).join("")}</div>`}
        ${f.message ? `<div class="${f.message.ok ? "replay ok" : "replay warn"}">${esc(f.message.text)}</div>` : ""}`;
    }
    return `<div class="card" id="ai-form"><h2>${f.id ? `Change ${esc(this._aiConn(f.id)?.name || "the connection")}` : "New connection"}</h2>
      ${f.id ? "" : field("ai-type", "Kind", `<select id="ai-type"><option value="">Pick one…</option>${types.map((t) => `<option value="${esc(t.type)}" ${t.type === f.type ? "selected" : ""}>${esc(t.label)}</option>`).join("")}</select>`)}
      ${body}
      <div class="actions">${spec ? `<button class="primary" id="ai-save" ${busy ? "disabled" : ""}>${this._ai.busy === "save" ? "Saving…" : "Save"}</button>
        <button class="ghost" id="ai-try" ${busy ? "disabled" : ""}>${f.testing ? `<span class="spin"></span> Testing…` : "Test"}</button>` : ""}
        <button class="ghost" id="ai-cancel">Cancel</button></div></div>`;
  }

  _aiBind(root) {
    root.querySelectorAll("[data-aiuse]").forEach((s) => s.addEventListener("change", () => this._aiUse(s.dataset.aiuse, s.value)));
    root.querySelectorAll("[data-aitab]").forEach((b) => b.addEventListener("click", () => { this._go("ai"); this.scrollIntoView({ block: "start" }); }));
    root.querySelectorAll("[data-aitest]").forEach((b) => b.addEventListener("click", () => this._aiTest(b.dataset.aitest)));
    root.querySelectorAll("[data-aiedit]").forEach((b) => b.addEventListener("click", () => this._aiEdit(this._aiConn(b.dataset.aiedit))));
    root.querySelectorAll("[data-aidelete]").forEach((b) => b.addEventListener("click", () => {
      const conn = this._aiConn(b.dataset.aidelete);
      if (conn && confirm(`Delete the connection "${conn.name}" and its key?`)) {
        this._aiDo("delete", "delete", { connection_id: conn.id }).then((error) => this._toast(error || `${conn.name} is deleted.`, !!error));
      }
    }));
    root.querySelector("#ai-add")?.addEventListener("click", () => this._aiEdit(null));
    const f = this._ai.form;
    if (!f) return;
    root.querySelector("#ai-type")?.addEventListener("change", (e) => {
      const spec = this._aiSpec(e.target.value);
      Object.assign(f, { type: e.target.value, model: spec?.default_model || "", url: "", api_key: "", models: null, message: null });
      f.use = f.use.filter((job) => spec?.jobs.includes(job));
      if (spec && !spec.jobs.includes("llm")) f.use = [this._ai.data.active.decision === "local" ? "decision" : "decision_backup"];
      this._render(true);
    });
    root.querySelectorAll("[data-aifield]").forEach((el) => {
      el.addEventListener(el.tagName === "SELECT" ? "change" : "input", () => { f[el.dataset.aifield] = el.value; });
    });
    root.querySelectorAll("[data-aijob]").forEach((el) => el.addEventListener("change", () => {
      const job = el.dataset.aijob;
      const other = DECIDES.includes(job) && el.checked ? DECIDES.find((j) => j !== job) : null;  // one of the two
      f.use = f.use.filter((j) => j !== job && j !== other).concat(el.checked ? [job] : []);
      root.querySelectorAll("[data-aijob]").forEach((box) => { box.checked = f.use.includes(box.dataset.aijob); });
    }));
    root.querySelector("#ai-think")?.addEventListener("change", (e) => { f.think = e.target.checked; });
    root.querySelector("#ai-typing")?.addEventListener("click", () => { f.typing = true; this._render(true); });
    root.querySelector("#ai-models")?.addEventListener("click", () => this._aiModels());
    root.querySelector("#ai-try")?.addEventListener("click", () => this._aiTry());
    root.querySelector("#ai-save")?.addEventListener("click", () => this._aiSave());
    root.querySelector("#ai-cancel")?.addEventListener("click", () => { this._ai.form = null; this._render(true); });
  }

  async _cancelRun() {
    if (this._cancelling) return;
    this._cancelling = true;
    this._renderLive();
    try {
      await this._hass.callWS({ type: "automation_advisor/cancel" });
    } catch (e) {
      this._fail(e, "Cancel failed: ");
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
      this._result = res.skipped ? { skipped: true } : res.cancelled ? { cancelled: true } : res.report || {};
      this._tab = "pending";
    } catch (e) {
      this._fail(e, "Analysis failed: ");
    }
    delete this._busy.__run;
    this._cancelling = false;
    await this._load();
  }

  _buildBox() {
    const b = this._build;
    const notes = b.notes ? `<div class="result"><button class="close" id="build-notes-close" aria-label="Close notes">✕</button><p><b>Notes from Jarvis:</b> ${esc(b.notes)}</p></div>` : "";
    if (!b.open) {
      return notes;
    }
    const opts = (b.devices || []).map((d) => `<option value="${esc(d.id)}" ${d.id === b.device ? "selected" : ""}>${esc(d.name)}${d.area ? ` — ${esc(d.area)}` : ""}${d.model ? ` (${esc(d.model)})` : ""}</option>`).join("");
    return `${notes}<div class="card fixcard">
      <h2>Set something up with Jarvis</h2>
      <p class="small">Say what you want. If it is about one device (a new remote, sensor or plug), pick it so Jarvis sees its exact buttons and events. You review, edit and approve before anything changes.</p>
      ${b.devices === null ? `<p class="small">Loading your devices…</p>` : `
      <select id="build-device" aria-label="Device"><option value="">No specific device</option>${opts}</select>
      <textarea id="build-request" class="problem" aria-label="What should Jarvis set up?" placeholder="e.g. Use my new IKEA 4-button remote for the bedroom: up = lights on, down = off, left/right = dimmer/brighter.">${esc(b.request)}</textarea>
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
    this._showNew();
  }

  _showNew() {
    this.shadowRoot.querySelector(".card.highlight")?.scrollIntoView({ block: "center" });
  }

  _fixBox() {
    const f = this._fix;
    if (!f.open) return "";
    const opts = (f.list || []).map((a) => `<option value="${esc(a.entity_id)}" ${a.entity_id === f.automation ? "selected" : ""}>${esc(a.alias)}${a.enabled ? "" : " (off)"}</option>`).join("");
    return `<div class="card fixcard">
      <h2>Ask Jarvis to fix an automation</h2>
      <p class="small">Pick the automation and say what goes wrong. Jarvis checks the automation, its traces and recent device activity, then proposes a fix with a replay on your history.</p>
      ${f.list === null ? `<p class="small">Loading your automations…</p>` : `
      <select id="fix-auto" aria-label="Automation"><option value="">Choose an automation…</option>${opts}</select>
      <textarea id="fix-problem" class="problem" aria-label="What goes wrong?" placeholder="e.g. The basement lights stay on for hours after everyone has left. / It turns the light on during the day. / It never runs.">${esc(f.problem)}</textarea>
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
    if (!target.error) this._showNew();
  }

  _applyFix(rec) {
    const r = rec.result || {};
    if (rec.status !== "accepted" || !r.entity_id || r.deleted || !this._aiConfigured()) return "";
    const st = this._applyAsk[rec.id] || { text: "", busy: false, error: null };
    this._applyAsk[rec.id] = st;
    return `<div class="ask applyask">
      <input type="text" data-applyask="${esc(rec.id)}" aria-label="What is wrong with it?" placeholder="Not working as expected? Tell Jarvis what's wrong" value="${esc(st.text)}">
      <button data-applygo="${esc(rec.id)}" data-entity="${esc(r.entity_id)}" ${st.busy ? "disabled" : ""}>${st.busy ? "Jarvis is looking at it…" : "Ask Jarvis for a fix"}</button>
    </div>${st.error ? `<div class="error">${esc(st.error)}</div>` : ""}`;
  }

  _edited(s) {
    const e = (s.evidence?.edits || []).slice(-1)[0];
    if (!e) return "";
    return `<p class="small edited">${e.how === "yaml" ? "Edited by you (YAML)." : `Changed by Jarvis as you asked: “${esc(e.instruction)}”.`} The replay below is for this version.</p>`;
  }

  _editLinks(rec) {
    if (!rec.suggestion.automation) return "";
    const id = esc(rec.id);
    const mode = this._editing[rec.id];
    const editable = rec.status !== "accepted";
    return `${editable ? `<button class="link" data-edit="${id}" data-mode="ai" aria-expanded="${mode === "ai"}">Change with Jarvis</button>` : ""}
      <button class="link" data-edit="${id}" data-mode="yaml" aria-expanded="${mode === "yaml"}">${editable ? "Edit YAML" : "Show YAML"}</button>
      ${rec.yaml ? `<button class="link" data-copy="${id}" data-copy-kind="yaml">${this._copied[rec.id] === "yaml" ? "Copied" : "Copy YAML"}</button>` : ""}`;
  }

  _editor(rec) {
    if (!rec.suggestion.automation) return "";
    const id = esc(rec.id);
    const mode = this._editing[rec.id];
    const busy = this._busy[rec.id];
    const editable = rec.status !== "accepted";
    let out = "";
    if (mode === "yaml") {
      const draft = this._drafts[rec.id] ?? rec.yaml ?? "";
      out += `<textarea class="yaml" data-draft="${id}" aria-label="Automation as YAML" spellcheck="false" ${editable ? "" : "readonly"}>${esc(draft)}</textarea>`;
      if (editable) out += `<div class="actions"><button class="primary" data-save="${id}" ${busy ? "disabled" : ""}>${busy === "save" ? "Checking and replaying…" : "Save and re-check"}</button>
        <button class="ghost" data-reset="${id}">Undo my changes</button></div>`;
    }
    if (mode === "ai") {
      out += `<div class="ask"><input type="text" data-ask="${id}" aria-label="What should change?" placeholder="e.g. only after 10 pm · also turn on the strip · wait 15 minutes instead"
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
    const bt = s.evidence?.backtest;
    const parts = [];
    if (bt && bt.supported !== false) {
      if (bt.actions != null) parts.push(`${bt.actions} replayed event(s)`);
      if (bt.good_rate != null) parts.push(`${Math.round(bt.good_rate * 100)}% good`);
      if (bt.unwanted_pct != null) parts.push(`${bt.unwanted_pct}% unwanted`);
    }
    return `<span class="pct" title="${esc(parts.join(" · "))}">${pct >= 80 ? "High" : pct >= 60 ? "Medium" : "Low"} confidence · ${pct}%</span>`;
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

  /** [the two thumbs, what opens below them] */
  _feedbackBar(rec) {
    const id = esc(rec.id);
    const fb = rec.feedback;
    const busy = this._fbBusy[rec.id];
    const negOpen = Boolean(this._negOpen[rec.id]);
    const posActive = fb?.rating === "positive";
    const negActive = fb?.rating === "negative";
    const reasonText = fb?.reason ? ` (${esc(FEEDBACK_REASON_LABEL[fb.reason] || fb.reason)})` : "";
    const statusTxt = fb ? `<span class="small fb-status">${posActive ? "Marked helpful" : `Noted${reasonText}`}</span>` : "";
    const chips = negOpen ? `<div class="fb-reasons">
      <span class="small">Why? (optional):</span>
      ${NEGATIVE_REASONS.map(([code, label]) =>
        `<button class="chip-btn" data-fb-id="${id}" data-fb-rating="negative" data-fb-reason="${code}" ${busy ? "disabled" : ""}>${esc(label)}</button>`
      ).join("")}
      <button class="chip-btn" data-fb-id="${id}" data-fb-rating="negative" ${busy ? "disabled" : ""}>Just thumbs down</button>
    </div>` : "";
    const err = this._fbErr[rec.id] ? `<div class="error">${esc(this._fbErr[rec.id])}</div>` : "";
    return [`<span class="fb-row">${statusTxt}
      <button class="icon-btn ${posActive ? "on-pos" : ""}" data-fb-id="${id}" data-fb-rating="positive" data-fb-reason="helpful" title="Thumbs up (helpful)" aria-label="Thumbs up" ${busy ? "disabled" : ""}>👍</button>
      <button class="icon-btn ${negActive || negOpen ? "on-neg" : ""}" data-fb-neg-toggle="${id}" title="Thumbs down (give feedback)" aria-label="Thumbs down" aria-expanded="${negOpen ? "true" : "false"}" ${busy ? "disabled" : ""}>👎</button></span>`, chips + err];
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
      ? (rep.new ? `<b>${esc(rep.new)} new suggestion${rep.new === 1 ? "" : "s"}</b> below.` : "<b>No new suggestions.</b>")
      : "Last analysis:";
    const health = (rep.automations || []).map((h) =>
      `<li>${esc(h.alias)}: ran ${esc(h.runs)}×, kept ${esc(h.kept_pct)}%${h.undone ? ` (undone ${esc(h.undone)}×)` : ""}</li>`).join("");
    const near = (rep.near_misses || []).map((n) => `<li>${esc(n)}</li>`).join("");
    const ai = rep.ai;
    const aiLine = !ai ? "" : ai.error
      ? `<p class="small bad">AI step failed (${esc(ai.entity)}): ${esc(ai.error)}.</p>`
      : `<p class="small">AI (${esc(ai.entity)}) got ${esc(rep.leads ?? 0)} lead(s) from the statistics, proposed ${esc(ai.proposed)} item(s)${ai.revised ? `, revised ${esc(ai.revised)}` : ""}; ${esc(ai.accepted.length)} held up on your history.</p>`;
    const aiRejected = (ai?.rejected || []).map((r) => `<li>${esc(r.title)}: ${esc(r.reason)}</li>`).join("");
    const open = this._open.__report;
    return `
      <div class="result">
        ${fresh ? `<button class="close" id="close-result" aria-label="Close">✕</button>` : ""}
        <p>${lead} ${esc(rep.headline || "")}</p>
        <p class="small">Looked at ${esc(rep.events ?? 0)} events over ${esc(rep.days ?? 0)} day(s): ${esc(rep.targets ?? 0)} lights/switches, ${esc(rep.sensors ?? 0)} sensors,
          ${esc(rep.manual_actions ?? 0)} changes by hand, ${esc(rep.automated_actions ?? 0)} by automations.${fresh && rep.pending != null ? ` ${esc(rep.pending)} suggestion(s) waiting for you.` : ""}</p>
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
    } catch (e) {
      this._fail(e);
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
        `<button class="${i === 0 ? "primary" : ""} ${o === "delete" ? "danger" : ""}" data-id="${esc(rec.id)}" data-action="${esc(o)}" ${busy ? "disabled" : ""}>${busy === o ? "Working…" : esc(label(o))}</button>`
      ).join("");
      buttons += rec.status === "pending"
        ? `<button class="ghost" data-id="${esc(rec.id)}" data-action="dismiss" ${busy ? "disabled" : ""}>Dismiss</button>`
        : `<button class="ghost" data-id="${esc(rec.id)}" data-action="restore" ${busy ? "disabled" : ""}>Move back to suggestions</button>`;
    } else if (rec.status === "accepted") {
      const r = rec.result || {};
      const canRollback = Boolean(r && !r.manual && !r.rolled_back && (!this._data?.source || this._data.source.can_write));
      if (canRollback) {
        buttons = `<button class="danger" data-id="${esc(rec.id)}" data-action="rollback" ${busy ? "disabled" : ""}>${busy === "rollback" ? "Rolling back…" : "Roll back"}</button>`;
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
    const [thumbs, reasons] = this._feedbackBar(rec);
    const e = s.evidence || {};
    const exact = [e.exactly ? `<p class="small">${esc(e.exactly)}</p>` : "",
      s.target_automation ? `<p class="small">Automation: <code>${esc(s.target_automation)}</code></p>` : ""].join("");
    const key = `exact-${rec.id}`;

    return `
      <div class="card ${this._highlight === rec.id ? "highlight" : ""}">
        <div class="head">
          <span class="chip ${esc(s.kind)}">${esc(this._chip(s))}</span>
          ${this._healthPill(rec)}
          ${this._confBadge(s)}
        </div>
        <h2>${esc(s.title)}</h2>
        ${e.does ? `<p class="does">${esc(e.does)}</p>` : ""}
        ${e.asked ? `<p class="small edited">You asked: “${esc(e.asked)}”${e.device ? ` (device: ${esc(e.device)})` : ""}</p>` : ""}
        ${s.description ? `<p><b>Why:</b> ${esc(s.description)}</p>` : ""}
        ${this._edited(s)}
        ${this._replaySection(s)}
        ${exact ? `<details data-open="${esc(key)}" ${this._open[key] ? "open" : ""}><summary class="small">Exact steps</summary>${exact}</details>` : ""}
        ${meta ? `<p class="small">${meta}</p>` : ""}
        ${historyHtml}
        ${rec.result?.manual ? `<div class="manual"><p>${esc(rec.result.instructions)}</p>
          ${rec.result.yaml ? `<pre>${esc(rec.result.yaml)}</pre><button class="primary" data-copy="${esc(rec.id)}" data-copy-kind="manual">${manualCopyLabel}</button>` : ""}</div>` : ""}
        ${this._editor(rec)}
        ${buttons ? `<div class="actions">${buttons}</div>` : ""}
        <div class="card-foot">${this._editLinks(rec)}${thumbs}</div>
        ${reasons}
        ${this._applyFix(rec)}
      </div>`;
  }

  /** Who writes the automations, and a way to change it. */
  _writer(d) {
    const p = d.provider || {};
    const several = (this._ai.data?.connections || []).filter((c) => c.jobs.includes("llm")).length > 1;
    const label = p.model && p.model !== p.label ? `${p.label} · ${p.model}` : p.label || "AI";
    return `<span>Written by</span>
      ${several ? `<select data-aiuse="llm" aria-label="AI that writes automations" ${this._ai.busy ? "disabled" : ""}>${this._aiOptions("llm")}</select>`
        : `<button class="link" data-aitab="1">${esc(label)}</button>`} ${this._aiWhere(p.is_local)}
      ${d.privacy_mode === "anonymized" ? `<span class="pill privacy" title="People and trackers get other names in what is sent to the AI">🛡️ Anonymized</span>` : ""}`;
  }

  _suggestionBlocks() {
    const d = this._data;
    if (!d) return [["load", this._loadError ? "" : `<div class="empty">Loading…</div>`]];
    const ready = this._aiConfigured(d);
    const running = this._busy.__run || d.running;
    const all = this._items(this._tab);
    const list = this._filteredItems(this._tab);
    const filtering = Boolean((this._filter.query || "").trim() || this._filter.category);
    const status = `<div class="card status-card">
      <div class="status"><span>Last analysis ${ago(d.last_run)}${d.last_stats ? ` (${esc(d.last_stats.events)} events)` : ""}${d.manual_only ? "" : ` · next ${ago(d.next_run)}`}</span>
        ${d.test_mode ? `<span class="chip review">Test mode: existing automations ignored</span>` : ""}
        ${d.source?.mode === "remote" ? `<span class="${d.source.connected ? "" : "bad"}">Source: ${esc(d.source.location || d.source.label)} · ${d.source.connected ? "connected" : "not connected"} · ${d.source.can_write ? "changes allowed" : "read-only"}</span>` : ""}</div>
      ${ready ? `<div class="status">${this._writer(d)}</div>` : ""}
      <div class="actions"><button class="primary" id="run" ${running ? "disabled" : ""}>${running ? "Analysing…" : "Analyse now"}</button>
        ${ready && !this._build.open ? `<button id="build-open">Set something up…</button>` : ""}
        ${ready && !this._fix.open ? `<button id="fix-open">Fix an automation…</button>` : ""}</div></div>`;
    const subs = [["pending", "New"], ["accepted", "Applied"], ["dismissed", "Dismissed"]].map(([id, label]) =>
      `<button data-tab="${id}" class="${this._tab === id ? "on" : ""}" aria-pressed="${this._tab === id}">${label} (${this._items(id).length})</button>`).join("");
    const cats = [...new Set(all.map((r) => this._chipKey(r.suggestion || {})))];
    const labels = { ai_create: "Jarvis: new automation", ai_modify: "Jarvis: fix an automation", ai_built: "Jarvis: set up on request",
      ai_remove: "Jarvis: remove an automation" };
    const filter = all.length > 3 || filtering ? `<input id="filter-query" type="search" placeholder="Search" value="${esc(this._filter.query)}" aria-label="Search suggestions">
      <select id="filter-cat" aria-label="Kind of suggestion"><option value="">All kinds</option>${[...new Set([...cats, ...(this._filter.category ? [this._filter.category] : [])])].map((c) =>
        `<option value="${esc(c)}" ${this._filter.category === c ? "selected" : ""}>${esc(labels[c] || CATEGORY[c] || c)}</option>`).join("")}</select>` : "";
    const empty = filtering ? "Nothing matches your search." : {
      pending: d.last_run ? (ready ? "Nothing new right now. Jarvis keeps watching and asks the AI again on schedule." : "Nothing yet: connect an AI first.")
        : "The first analysis runs a few minutes after start-up. You can also run it now.",
      dismissed: `Dismissed suggestions stay here for ${esc(d.retention_days ?? 30)} days.`,
      accepted: "Nothing applied yet. What you accept shows up here, with how well it works.",
    }[this._tab];
    const report = this._tab !== "pending" ? "" : this._result ? this._report(this._result, true) : all.length ? "" : this._report(d.last_report, false);
    return [["status", status], ["build", this._buildBox()], ["fix", this._fixBox()],
      ["sub", `<div class="sub-row"><div class="seg" role="group" aria-label="Which suggestions">${subs}</div>${filter ? `<div class="filter-bar">${filter}</div>` : ""}</div>`],
      ["fresh", this._result ? report : ""],
      ...(list.length ? list.map((r) => [`card-${r.id}`, this._card(r)]) : [["empty", `<div class="empty">${empty}</div>`]]),
      ["report", this._result ? "" : report],
      ["clear", (d.suggestions || []).length && !running ? `<p class="page-foot"><button class="link danger-link" id="clear">Remove all suggestions…</button></p>` : ""]];
  }

  _bindCardEvents(container) {
    if (!container) return;
    container.querySelector("#run")?.addEventListener("click", () => this._run());
    container.querySelector("#clear")?.addEventListener("click", () => this._clear());
    const fq = container.querySelector("#filter-query");
    fq?.addEventListener("input", () => { this._filter.query = fq.value; this._render(true); });
    container.querySelector("#filter-cat")?.addEventListener("change", (e) => { this._filter.category = e.target.value; this._render(true); });
    container.querySelector("#close-result")?.addEventListener("click", () => { this._result = null; this._render(true); });
    container.querySelector("#toggle-report")?.addEventListener("click", () => { this._open.__report = !this._open.__report; this._render(true); });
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
      this._render(true);
    }));
    container.querySelectorAll("[data-fb-id]").forEach((b) => b.addEventListener("click", () => {
      this._feedback(b.dataset.fbId, b.dataset.fbRating, b.dataset.fbReason || null);
    }));
    container.querySelectorAll("[data-applyask]").forEach((t) => {
      t.addEventListener("input", () => { this._applyAsk[t.dataset.applyask].text = t.value; });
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
    });
    container.querySelectorAll("[data-ask]").forEach((t) => {
      t.addEventListener("input", () => { this._asks[t.dataset.ask] = t.value; });
      t.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && t.value.trim()) this._edit(t.dataset.ask, { instruction: t.value.trim() }, "ask"); });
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

  /** Show a change at once; the answer from Home Assistant confirms it or puts it back. */
  _rtNow(change, action, extra) {
    if (this._rt.status) change(this._rt.status);
    return this._rtControl(action, extra);
  }

  async _rtControl(action, extra = {}) {
    const rt = this._rt;
    if (action === "reset" && !confirm("Reset Live control to the default decisions? Everything it learned from history and every AI change is dropped.")) return;
    if (RT_SLOW.has(action)) {
      if (rt.pending) return;
      rt.pending = action;
    }
    if (action === "propose") rt.result = null;
    this._render(true);
    let info = "";
    try {
      const res = await this._hass.callWS({ type: "automation_advisor/realtime/control", action, ...extra });
      if (action === "propose") {
        if (res?.result && res.result.ok === false) {
          rt.result = `The AI's answer was not usable${res.result.problems?.length ? `: ${res.result.problems.join("; ")}` : "."}${res.result.notes ? ` ${res.result.notes}` : ""}`;
        } else rt.request = "";
      } else if (action === "export_yaml" && res?.result) {
        rt.exportedYaml = res.result.yaml || (res.result.config ? toYaml(res.result.config) : null);
        if (!rt.exportedYaml) info = res.result.reason || "This decision has no static YAML equivalent.";
      } else if (action === "takeover_candidates" && res?.result) {
        rt.candidates = res.result.candidates || [];
      } else if (action === "takeover_preview" && res?.result) {
        if (extra.automation) rt.preview[extra.automation] = res.result;
      } else if (action === "takeover" || action === "revert_takeover") {
        info = action === "takeover" ? "Handed over. The automation is off; you can take it back any time."
          : "The automation is on again and does its job itself.";
        if (rt.takeoverOpen) {
          try {
            const c = await this._hass.callWS({ type: "automation_advisor/realtime/control", action: "takeover_candidates" });
            rt.candidates = c?.result?.candidates || rt.candidates;
          } catch (_) {}
        }
      } else if (action === "feedback_wrong") {
        info = this._rtModel() ? "Noted. The model is told about it from the next decision on, and the device is left alone for a while."
          : extra.auto_heal ? "Recorded feedback and drafted an AI fix proposal below." : "Noted. The local model learned from it.";
      } else if (action === "rollback") {
        info = "Rolled back the decisions.";
      } else if (action === "configure_decider" && "notes" in extra) {
        rt.notes = null; info = "Saved. It goes along with every decision.";
      }
      if (res?.status && rt.status) {
        const { records, ...rest } = res.status;  // keep the record list from the last full status
        Object.assign(rt.status, rest);
      }
    } catch (e) {
      this._fail(e);
      info = "";
    }
    if (RT_SLOW.has(action)) rt.pending = null;
    if (info) this._toast(info);
    await this._rtLoad(true);
  }

  /** The connected decision model, or null while the built-in local model decides. */
  _rtModel() {
    const d = this._rt.status?.decider;
    return d && d.id !== "local" ? d : null;
  }

  _rtName(entityId) {
    if (!entityId) return "";
    const root = (this._rt.status?.roots || []).find((r) => r.target === entityId && r.name);
    return root?.name || this._hass?.states?.[entityId]?.attributes?.friendly_name || entityId;
  }

  _rtArea(id) {
    return (this._rt.status?.roots || []).find((r) => r.area_id === id && r.area_name)?.area_name || id;
  }

  /** What was done, in words: "on at 52%", "close", "heat to 21°". */
  _rtAction(a, target) {
    const d = a.data || {};
    const verb = String(a.service || "").split(".").pop();
    const pct = d.brightness_pct ?? (d.brightness != null ? d.brightness / 2.55 : d.percentage ?? d.position);
    const words = { turn_on: "on", turn_off: "off", open_cover: "open", close_cover: "close", set_cover_position: "move",
      set_percentage: "speed", set_hvac_mode: d.hvac_mode, set_temperature: "set", media_play: "play", media_pause: "pause", media_stop: "stop" };
    const known = ["brightness_pct", "brightness", "percentage", "position", "hvac_mode", "temperature", "transition"];
    const rest = Object.entries(d).filter(([k]) => !known.includes(k)).map(([k, v]) => `${k} ${typeof v === "object" ? JSON.stringify(v) : v}`);
    const who = a.entity_id && a.entity_id !== target ? `${this._rtName(a.entity_id)} ` : "";
    return `${who}${words[verb] || verb.replace(/_/g, " ")}${pct != null ? ` ${verb === "turn_on" ? "at" : "to"} ${Math.round(pct)}%` : ""}${d.temperature != null ? ` to ${d.temperature}°` : ""}${rest.length ? ` (${rest.join(", ")})` : ""}`;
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

  /** The same thing done to several devices of a room at the same moment is one line that opens. */
  _rtRecords(recs, busy) {
    const roomOf = Object.fromEntries((this._rt.status?.roots || []).map((r) => [r.target, r.area_id]));
    const kind = (r) => (r.target && roomOf[r.target] && String(r.root || "").startsWith("model:") && ["acted", "shadow"].includes(r.status)
      ? JSON.stringify([roomOf[r.target], r.status, r.trigger, (r.actions || []).map((a) => a.service)]) : null);
    const groups = [];
    for (const r of recs) {
      const last = groups[groups.length - 1], k = kind(r);
      if (last && k && last.kind === k && Math.abs(last.items[0].ts - r.ts) < 2 && !last.items.some((x) => x.target === r.target)) last.items.push(r);
      else groups.push({ kind: k, items: [r] });
    }
    return groups.map((g) => (g.items.length === 1 ? this._rtRecord(g.items[0], busy) : this._rtRoomRecord(g.items, roomOf, busy))).join("");
  }

  _rtRoomRecord(items, roomOf, busy) {
    const r = items[0];
    const key = `${r.ts}|${roomOf[r.target]}|all`;
    const open = !!this._rt.openRec[key];
    const acts = [...new Set(items.map((x) => this._rtActs(x)))];
    const ms = Math.max(...items.map((x) => x.latency_ms ?? -1));
    const [word, cls] = RT_STATUS[r.status];
    return `<div class="rtrec">
      <button class="rtrec-head" data-rtrec="${esc(key)}" aria-expanded="${open}">
        <span class="small rttime">${esc(clock(r.ts))}</span>
        <span class="rtname">${esc(this._rtArea(roomOf[r.target]))}</span>
        <span class="chip rt-${esc(cls)}">${esc(word)}</span>
        <span class="small rtact">${esc(acts.length === 1 ? `${items.length} devices ${acts[0]}` : items.map((x) => `${this._rtName(x.target)} ${this._rtActs(x)}`).join(", "))}</span>
        <span class="small rtmeta">${esc([this._rtTrigger(r.trigger), ms >= 0 ? `${Math.round(ms)} ms` : ""].filter(Boolean).join(" · "))}</span>
      </button>
      ${open ? `<div class="rttrace">${items.map((x) => this._rtRecord(x, busy)).join("")}</div>` : ""}
    </div>`;
  }

  _rtActs(r) {
    const dim = String(r.reason || "").match(/soft off: dimmed, off in (\d+)s/);
    const acts = (r.actions || []).map((a) => this._rtAction(a, r.target)).join(", ");
    return dim ? `${acts.replace(/^on at/, "dimmed to")}, off in ${dim[1]} s` : acts;
  }

  _rtTrigger(trigger) {
    if (!trigger) return "";
    return { tick: "timer", vacant: "room empty", soft_off: "room empty", check: "check afterwards" }[trigger] || this._rtName(trigger);
  }

  _rtRecord(r, busy) {
    const key = `${r.ts}|${r.root}`;
    const open = !!this._rt.openRec[key];
    const status = String(r.status || "");
    const [word, cls] = RT_STATUS[status] || [status.replace("skipped:", "").replace(/_/g, " "), "skip"];
    const acts = this._rtActs(r);
    const trace = (r.trace || []).map((st) => {
      const out = typeof st.output === "number" ? Math.round(st.output * 100) / 100 : st.output ?? "—";
      const conf = typeof st.confidence === "number" ? ` <span class="small">(${Math.round(st.confidence * 100)}%)</span>` : "";
      const probs = st.probs ? Object.entries(st.probs).map(([k, v]) => `${k} ${Math.round(v * 100)}%`).join(", ") : "";
      return `<div class="tstep" style="padding-left:${Math.max(0, st.depth || 0) * 16}px" title="${esc(probs)}"><code>${esc(st.decision_id)}</code> → <b>${esc(out)}</b>${conf}${probs ? ` <span class="small">[${esc(probs)}]</span>` : ""}</div>`;
    }).join("");
    const byModel = String(r.root || "").startsWith("model:");
    const canFeedback = (status === "acted" || (status === "shadow" && !byModel)) && r.root && r.target;
    return `<div class="rtrec">
      <button class="rtrec-head" data-rtrec="${esc(key)}" aria-expanded="${open}">
        <span class="small rttime">${esc(clock(r.ts))}</span>
        <span class="rtname">${esc(this._rtName(r.target) || (byModel && this._rtArea(r.root.slice(6))) || r.root)}</span>
        <span class="chip rt-${esc(cls)}">${esc(word)}</span>
        <span class="small rtact">${esc([acts, status === "skipped:error" || !acts ? r.reason : ""].filter(Boolean).join(" · "))}</span>
        <span class="small rtmeta">${esc([this._rtTrigger(r.trigger), r.latency_ms != null ? `${r.latency_ms < 10 ? Math.round(r.latency_ms * 10) / 10 : Math.round(r.latency_ms)} ms` : ""].filter(Boolean).join(" · "))}</span>
      </button>
      ${open ? `<div class="rttrace">${r.reason && acts ? `<p class="small">${esc(r.reason)}</p>` : ""}${trace || `<p class="small">No further details.</p>`}
        ${canFeedback ? `<div class="actions">
          <button class="ghost" data-rtwrong="${esc(r.root)}" data-target="${esc(r.target)}" data-ts="${esc(r.ts)}" ${busy ? "disabled" : ""}>That was wrong</button>
          ${byModel ? "" : `<button class="link" data-rtheal="${esc(r.root)}" data-target="${esc(r.target)}" data-ts="${esc(r.ts)}" ${busy ? "disabled" : ""}>Wrong: let the AI draft a fix</button>`}
        </div>` : ""}</div>` : ""}
    </div>`;
  }

  _rtRooms(s, busy) {
    const roots = s.roots || [];
    const areas = s.areas || [];
    const areaMap = Object.fromEntries(areas.map((a) => [a.id, a]));
    const roomModes = s.room_modes || {};
    const groups = new Map();
    for (const r of roots) {
      const aid = r.area_id || "_other";
      if (!groups.has(aid)) groups.set(aid, []);
      groups.get(aid).push(r);
    }
    if (!groups.size) {
      return `<p class="small">Nothing yet. Live control works with devices that have a room in Home Assistant, in rooms with a motion, presence, humidity or temperature sensor.</p>`;
    }
    return Array.from(groups.entries()).map(([aid, items]) => {
      const a = areaMap[aid];
      const title = a?.name || items[0]?.area_name || (aid === "_other" ? "No room" : aid);
      const rmode = roomModes[aid] || a?.mode || "auto";
      const pills = [];
      if (a?.occupied === true) pills.push(`<span class="chip rt-acted">occupied</span>`);
      else if (a?.occupied === false) pills.push(`<span class="chip">empty</span>`);
      if (a?.dark === true) pills.push(`<span class="chip">dark</span>`);
      if (a?.temp != null) pills.push(`<span class="chip">${Math.round(a.temp)}°</span>`);
      if (a?.humidity != null) pills.push(`<span class="chip">${Math.round(a.humidity)}% RH</span>`);
      if (a?.media_playing) pills.push(`<span class="chip rt-shadow">media</span>`);
      const vscale = (s.vacancy_scale || {})[aid];
      if (vscale && Math.abs(vscale - 1) > 0.05) pills.push(`<span class="chip" title="People switched the lights back on, so it waits longer before switching off">waits ×${Math.round(vscale * 10) / 10}</span>`);
      const modeCtrl = aid !== "_other" ? `<div class="seg" role="group" aria-label="${esc(title)}: what live control may do">
        ${MODES.map(([label, m]) => `<button class="${rmode === m ? "on" : ""}" aria-pressed="${rmode === m}" data-rtroom="${esc(aid)}" data-mode="${m}" ${busy ? "disabled" : ""}>${label}</button>`).join("")}
      </div>` : "";
      const model = this._rtModel();
      const pendingOff = model?.pending_off || {};
      const rows = items.map((r) => {
        const name = r.name || this._rtName(r.target) || r.id;
        const off = pendingOff[r.target];
        const st = this._hass?.states?.[r.target]?.state;
        const held = (s.holds || {})[r.target];
        const mode = r.blocked ? `<span class="chip rt-skip" title="One of your automations controls it, or it is on the list of ignored entities. Live control leaves it alone.">left to your automation</span>`
          : rmode !== "auto" ? `<span class="small">same as the room</span>`
          : `<select data-rtdevice="${esc(r.target)}" aria-label="${esc(name)}: what live control may do" ${busy ? "disabled" : ""}>${MODES.map(([label, , m]) =>
            `<option value="${m}" ${(r.mode || "live") === m ? "selected" : ""}>${label}</option>`).join("")}</select>`;
        return `<li class="rtdev"><div class="rtdev-main">
            <b>${esc(name)}</b>
            ${st ? `<span class="chip ${st === "on" ? "rt-acted" : ""}">${esc(st)}</span>` : ""}
            ${off ? `<span class="chip rt-planned" title="${esc(model.name)} chose ${Math.round(off.after_s / 6) / 10} min after the last motion">off at ${esc(at(off.due))}</span>` : ""}
            ${held > Date.now() / 1000 ? `<button class="toggle" data-rthold="${esc(r.target)}" title="Someone changed it by hand. Press to let live control have it again now.">left alone until ${esc(at(held))} ✕</button>` : ""}
            ${!model && r.observations ? `<span class="small">learned from ${esc(r.observations)} times</span>` : ""}
            ${r.description ? `<div class="small">${esc(r.description)}</div>` : ""}
          </div>
          <div class="rtdev-ctrls">${model ? "" : `<button class="link" data-rtyaml="${esc(r.id)}" ${busy ? "disabled" : ""}>As automation</button>`}${mode}</div></li>`;
      }).join("");
      return `<div class="rtroom">
        <div class="rtroom-head"><h3>${esc(title)}</h3><span class="rtpills">${pills.join(" ")}</span>${modeCtrl}</div>
        <ul class="rtlist">${rows}</ul>
      </div>`;
    }).join("");
  }

  _rtTakeoverPicker(busy) {
    const rt = this._rt;
    if (!rt.takeoverOpen) return "";
    if (rt.candidates === null) {
      return `<div class="rtbox"><p class="small"><span class="spin"></span> Loading your automations…</p></div>`;
    }
    if (!rt.candidates.length) {
      return `<div class="rtbox"><p class="small">None of your automations switch a device live control knows.</p></div>`;
    }
    const rows = rt.candidates.map((c) => {
      const pv = rt.preview[c.automation];
      const pvHtml = pv ? `<div class="replay ${pv.false_actions > 2 ? "warn" : "ok"}" style="margin-top:6px">
        <b>The last ${esc(Math.round((pv.days || 0) * 10) / 10)} days again.</b> The automation acted ${esc(pv.automation_actions ?? 0)}×, people ${esc(pv.person_actions ?? 0)}×.
        Live control would have acted ${esc(pv.ai_actions ?? 0)}×: ${esc(pv.agreed_automation ?? 0)}× like the automation, ${esc(pv.agreed_person ?? 0)}× like the people, ${esc(pv.false_actions ?? 0)}× when nobody wanted it${pv.saved_min ? `. About ${esc(pv.saved_min)} min less on` : ""}.
      </div>` : "";
      return `<li class="rtdev" style="flex-direction:column;align-items:stretch">
        <div class="rtrow" style="margin:0;flex-wrap:wrap">
          <div style="flex:1;min-width:180px">
            <b>${esc(c.alias || c.automation)}</b>
            <span class="chip ${c.taken_over ? "rt-acted" : ""}">${c.taken_over ? "handed over" : (c.enabled ? "on" : "off")}</span>
            ${(c.uncontrolled || []).length ? `<span class="chip rt-skip" title="Nobody does this part after handing over: ${esc(c.uncontrolled.join(", "))}">${c.uncontrolled.length} device(s) live control can't do</span>` : ""}
            <div class="small">Switches ${esc((c.targets || []).map((t) => this._rtName(t)).join(", "))}</div>
          </div>
          <div class="rtdev-ctrls">
            ${this._rtModel() ? "" : `<button class="ghost" data-rtpreview="${esc(c.automation)}" ${busy ? "disabled" : ""}>${rt.pending === "takeover_preview" ? "Replaying…" : "Try on history"}</button>`}
            ${c.taken_over
              ? `<button class="ghost" data-rtrevert="${esc(c.automation)}" ${busy ? "disabled" : ""}>Take back</button>`
              : `<button class="primary" data-rttakeover="${esc(c.automation)}" ${busy ? "disabled" : ""}>Hand over</button>`}
          </div>
        </div>
        ${pvHtml}
      </li>`;
    }).join("");
    return `<div class="rtbox">
      <p class="small">Live control does the job from then on. The automation is turned off, never deleted, and you can take it back with one click.</p>
      <ul class="rtlist">${rows}</ul>
    </div>`;
  }

  _rtDecider(s) {
    const rt = this._rt;
    const g = this._rtModel();
    const dis = this._ai.busy ? "disabled" : "";
    const b = g?.backup;
    const down = g?.last_error ? `<div class="replay warn" style="margin-top:8px"><b>${esc(g.name)} is not answering</b>${g.down_since ? ` (it started ${ago(g.down_since)})` : ""}: ${esc(g.last_error)}.
      ${!b ? "Until it is back nothing new is switched on. Planned switch-offs still happen."
        : b.last_error ? `Its backup, ${esc(b.name)}, does not answer either: ${esc(b.last_error)}. What ${esc(g.name)} decided before in the same situation still counts.`
        : `${esc(b.name)} decides until it is back.`}</div>`
      : b?.last_error ? `<div class="replay warn" style="margin-top:8px"><b>The backup, ${esc(b.name)}, is not answering</b>: ${esc(b.last_error)}. It is not needed right now.</div>` : "";
    const picker = this._ai.data ? `<select data-aiuse="decision" aria-label="Decided by" ${dis}>${this._aiOptions("decision")}</select>`
      : `<span>${esc(s.decider?.name)}</span>`;
    return `<div class="rtset"><span>Decided by</span>${picker}${this._aiWhere(s.decider?.is_local)}
        ${g ? `<button class="link push" id="rt-settings" aria-expanded="${!!rt.settingsOpen}">${rt.settingsOpen ? "Close settings" : "Settings"}</button>` : ""}</div>
      ${down}
      ${g && rt.settingsOpen ? `<div class="rtbox">
        <p class="small">On every event the model gets the state of that room: device names, what is on, whether someone is in each room, how many people are home, time, weather and recent changes. ${g.is_local ? "It stays on your network." : "It leaves your home; what the provider does with it is in its terms."}</p>
        <div class="rtrow" style="flex-wrap:wrap"><label class="small" for="rt-conf">Only act when it is at least</label>
          <select id="rt-conf" ${dis}>${[0.5, 0.6, 0.7, 0.8, 0.9].map((v) => `<option value="${v}" ${Math.abs((g.min_confidence ?? 0.6) - v) < 0.01 ? "selected" : ""}>${Math.round(v * 100)}%</option>`).join("")}</select><span class="small">sure</span></div>
        ${this._ai.data ? `<div class="rtrow" style="flex-wrap:wrap"><label class="small" for="rt-backup">When it does not answer</label>
          <select id="rt-backup" data-aiuse="decision_backup" ${dis}>${this._aiOptions("decision_backup")}</select>
          <span class="small">${!b ? "" : b.last_error ? "not answering" : b.median_latency_ms != null ? `answers in ${(b.median_latency_ms / 1000).toFixed(1)} s` : ""}</span></div>
        <p class="small">What ${esc(g.name)} decided before in the same situation comes first; the backup decides the rest.</p>` : ""}
      </div>` : ""}`;
  }

  _rtWishes(g, busy) {
    const rt = this._rt;
    const text = rt.notes ?? g.notes ?? "";
    return `<div class="card fixcard"><h2>What it should know</h2>
      <p class="small">Your wishes in plain words, one per line. A line that names a room only counts for that room; the others count everywhere.</p>
      <textarea id="rt-notes" class="problem" aria-label="What it should know" maxlength="4000" placeholder="The kitchen lights can go off quickly.&#10;Keep it dim after 11 pm.&#10;The basement is always dark: full light whenever someone is there.">${esc(text)}</textarea>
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
    return `<div class="card"><h2>Should this be an automation?</h2>
      <p class="small">Asked after an action, at most once a day for the same devices. On yes, the AI that writes automations turns the recorded decisions into one, and it waits under Suggestions.</p>
      <ul class="rtlist">${list.map((h) => {
        const [cls, text] = label(h);
        const e = h.evidence || {};
        return `<li class="rtdev"><div class="rtdev-main"><b>${esc(h.title || `${h.area_name}: ${(h.targets || []).map((t) => this._rtName(t)).join(", ")}`)}</b>
          <span class="chip ${cls}">${esc(text)}</span> <span class="chip">${Math.round((h.p || 0) * 100)}% yes</span>
          <div class="small">${esc(h.event === "presence" ? "on motion" : String(h.event).replace(/_/g, " "))} · done ${esc(e.times_it_acted ?? 0)}× on ${esc(e.different_days ?? 0)} day(s), undone ${esc(e.times_people_undid_it ?? 0)}×${h.written_by ? ` · written by ${esc(h.written_by)}` : ""} · ${ago(h.ts)}</div>
          ${h.error ? `<div class="small bad">${esc(h.error)}</div>` : ""}</div>
          ${h.suggestion_status === "pending" ? `<div class="rtdev-ctrls"><button class="primary" data-rtreview="1">Review</button></div>` : ""}</li>`;
      }).join("")}</ul></div>`;
  }

  /** The live control tab as [key, html] blocks. */
  _rtBlocks() {
    const rt = this._rt;
    const s = rt.status;
    if (rt.available === null) return [["rt", `<div class="empty">Loading…</div>`]];
    if (!s) return [["rt", `<div class="error">Live control is not available: ${esc(rt.loadError || "no answer from Home Assistant")}</div>`]];
    if (!s.supported) {
      return [["rt", `<div class="card"><h2>Live control</h2><p>Live control only works when Jarvis runs inside the Home Assistant it controls, not when it is connected to another one.</p></div>`]];
    }
    const g = this._rtModel();
    const st = s.stats;
    const busy = !!(rt.pending || s.busy);
    const now = Date.now() / 1000;
    const sw = (id, on, label) => `<button class="switch ${on ? "on" : ""}" id="${id}" role="switch" aria-checked="${!!on}" aria-label="${esc(label)}"></button>`;
    const doing = !s.enabled ? "Off. Nothing is switched." : s.shadow ? "Shadow mode: it decides and writes down what it would do, but switches nothing."
      : "On. It switches devices by itself.";
    const badge = !g ? "" : `<span class="chip ${g.last_error ? "rt-error" : "rt-acted"}">${g.last_error ? "not answering" : g.median_latency_ms != null ? `answers in ${Math.round(g.median_latency_ms)} ms` : "ready"}</span>`;
    const intents = Object.entries(s.intents || {}).filter(([, until]) => until > now);
    const intentName = (k) => ({ guests: "Guests", quiet: "Quiet" })[k] || k.replace(/^(\w+):(.+)$/, (_, what, area) => `${{ keep_on: "Keep on", pause: "Paused" }[what] || what}: ${this._rtArea(area)}`);
    const live = new Set(s.live_domains || []);
    const settings = !st ? `<p class="small"><span class="spin"></span> Starting up…</p>` : `<div class="rtset"><label for="rt-home">Home mode</label>
        <select id="rt-home">${(s.home_modes || []).map((m) => `<option value="${esc(m)}" ${m === (s.home_mode || "auto") ? "selected" : ""}>${esc(m[0].toUpperCase() + m.slice(1))}</option>`).join("")}</select></div>
      <div class="rtset"><span>May switch</span><span class="chips">${(s.controlled_domains || []).map((dom) => `<button class="toggle" data-rtdomain="${esc(dom)}" aria-pressed="${live.has(dom)}">${live.has(dom) ? "✓ " : ""}${esc(DOMAIN_LABEL[dom] || dom)}</button>`).join("")}</span></div>
      <div class="rtset"><span>For a while</span><span class="chips">${intents.map(([k, until]) => `<button class="toggle" aria-pressed="true" data-rtclearintent="${esc(k)}" title="End it now">${esc(intentName(k))}: ${Math.max(1, Math.ceil((until - now) / 60))} min left ✕</button>`).join("")}
        ${[["guests", "Guests, 3 hours", 180], ["quiet", "Quiet, 2 hours", 120]].filter(([k]) => !intents.some(([on]) => on === k)).map(([k, label, min]) => `<button class="toggle" data-rtquickintent="${k}" data-minutes="${min}">+ ${label}</button>`).join("")}</span></div>`;
    const facts = !st ? [] : [`${st.acted ?? 0} switched`, ...(st.shadow ? [`${st.shadow} logged only`] : []), "since the last start",
      ...(g ? [`today ${g.requests_today ?? 0} questions to the model${g.cost_today_usd != null ? `, about $${Number(g.cost_today_usd).toFixed(2)}` : ""}`] : []),
      ...(g?.answers_reused ? [`${g.answers_reused} times the earlier answer still held`] : [])];
    const factText = facts.length ? `<p class="small">${esc(facts.join(" · ").replace(" · since", " since"))}</p>` : "";
    const head = `<div class="card">
      <div class="rtrow">${sw("rt-enable", s.enabled, "Live control")}<h2 class="rttitle"><label for="rt-enable">Live control</label></h2>${badge}${s.busy ? `<span class="small"><span class="spin"></span> ${esc(s.busy)}…</span>` : ""}</div>
      <p>${doing}</p>
      <div class="rtrow">${sw("rt-shadow", s.shadow, "Shadow mode")}<label for="rt-shadow">Shadow mode <span class="small">(try it out without switching anything)</span></label></div>
      ${this._rtDecider(s)}
      ${settings}
      ${st?.breakers ? `<p class="bad small">${esc(st.breakers)} device(s) are left alone for a few hours, because people kept undoing what it did.</p>` : ""}
      ${factText}
      ${rt.loadError ? `<p class="small bad">Could not refresh: ${esc(rt.loadError)}</p>` : ""}</div>`;
    if (!st) return [["rt-head", head]];

    const handed = (s.takeovers || []).map((t) => `<li class="rtrow"><span><b>${esc(t.alias || t.automation)}</b> <span class="small">${(t.targets || []).length} device(s)</span></span>
      <button class="ghost" data-rtrevert="${esc(t.automation)}" ${busy ? "disabled" : ""}>Take back</button></li>`).join("");
    const rows = new Set((s.roots || []).map((r) => r.target));
    const holds = Object.entries(s.holds || {}).filter(([e, until]) => until > now && !rows.has(e)).map(([e, until]) => `<li class="rtrow"><span>${esc(this._rtName(e))}</span>
      <span class="small">${Math.max(1, Math.ceil((until - now) / 60))} more min</span>
      <button class="ghost" data-rthold="${esc(e)}">Resume</button></li>`).join("");
    const notes = g ? "" : (s.notes || []).map((n) => `<li>${esc(n)}</li>`).join("");
    const rooms = `<div class="card">
      <h2>Rooms and devices</h2>
      <p class="small"><b>Acts</b>: switches by itself. <b>Shadow</b>: only writes down what it would do. <b>Paused</b>: left alone.${s.enabled && !s.shadow ? "" : ` Right now nothing is switched, because ${s.enabled ? "Shadow mode is on" : "live control is off"}.`}</p>
      ${this._rtRooms(s, busy)}
      ${rt.exportedYaml ? `<div class="rtbox"><div class="rtrow" style="margin:0"><b class="small">The same as a normal automation</b><button class="ghost push" id="rt-yaml-close">Close</button></div><pre>${esc(rt.exportedYaml)}</pre></div>` : ""}
      ${holds ? `<h3>Left alone for now</h3><p class="small">Someone changed these by hand.</p><ul class="rtlist">${holds}</ul>` : ""}
      ${handed ? `<h3>Automations it took over</h3><ul class="rtlist">${handed}</ul>` : ""}
      ${notes ? `<details data-open="rt-notes" ${this._open["rt-notes"] ? "open" : ""}><summary class="small">What isn't covered, and why (${(s.notes || []).length})</summary><ul class="small">${notes}</ul></details>` : ""}
      <div class="actions"><button id="rt-takeover-toggle" aria-expanded="${!!rt.takeoverOpen}">${rt.takeoverOpen ? "Close" : "Hand over an automation…"}</button></div>
      ${this._rtTakeoverPicker(busy)}
    </div>`;

    const recs = s.records || [];
    const quiet = recs.filter((r) => r.status === "abstained").length;
    const shown = rt.showAll ? recs : recs.filter((r) => r.status !== "abstained");
    const recent = `<div class="card"><div class="rtrow" style="margin:0 0 4px"><h2 class="rttitle">Recent decisions</h2>
        ${quiet ? `<button class="link" id="rt-all">${rt.showAll ? "Hide" : "Show"} ${quiet} without a change</button>` : ""}</div>
      ${shown.length ? this._rtRecords(shown, busy) : `<p class="small">${recs.length ? "Nothing had to change so far." : "None yet. They appear here when something happens in a room."}</p>`}
    </div>`;
    if (g) return [["rt-head", head], ["rt-wishes", this._rtWishes(g, busy)], ["rt-rooms", rooms], ["rt-handoffs", this._rtHandoffs(g)], ["rt-recent", recent]];

    const areaOpts = (s.areas || []).map((a) => `<option value="${esc(a.id)}" ${rt.area === a.id ? "selected" : ""}>${esc(a.name || a.id)}</option>`).join("");
    const history = s.history || [];
    const teach = `<div class="card fixcard"><h2>Teach it</h2>
      <p class="small">Say what you want in plain words. The AI turns it into rules and tries them on your history; nothing changes until you apply them.</p>
      ${areaOpts ? `<select id="rt-area" aria-label="Room"><option value="">Whole home</option>${areaOpts}</select>` : ""}
      <textarea id="rt-request" class="problem" aria-label="What should it do?" placeholder="e.g. Keep the hallway dim after 11 pm. / Close the living room blinds when it's sunny and hot. / Don't turn on bedroom lights during sleep mode.">${esc(rt.request)}</textarea>
      <div class="actions">
        <button class="primary" id="rt-propose" ${busy || !rt.request.trim() ? "disabled" : ""}>${rt.pending === "propose" || s.busy === "asking the AI" ? `<span class="spin"></span> The AI is thinking… (1–3 min)` : "Ask the AI"}</button>
        <button id="rt-train" ${busy ? "disabled" : ""}>${rt.pending === "train" || s.busy === "training" ? `<span class="spin"></span> Learning…` : "Learn from history"}</button>
      </div>
      ${rt.result ? `<div class="error">${esc(rt.result)}</div>` : ""}
      ${this._rtProposal(s.proposal, busy)}
      ${this._rtTrain(s)}
    </div>`;
    const skipped = Object.entries(st.skipped || {}).map(([k, n]) => `${k.replace(/_/g, " ")} ${n}`).join(", ");
    const tech = `<div class="card"><details data-open="rt-tech" ${this._open["rt-tech"] ? "open" : ""}><summary>Technical details</summary>
      <p class="small">${esc(st.evaluations ?? 0)} decisions looked at${st.p95_ms != null ? `, 95% of them within ${esc(st.p95_ms)} ms` : ""}. Rules: ${esc(s.graph_source || "?")}, version ${esc(s.graph_version ?? "?")}.${skipped ? ` Skipped: ${esc(skipped)}.` : ""}</p>
      ${history.length ? `<ul class="rtlist">${history.map((h) => `<li class="rtrow"><span class="small">Version ${esc(h.version)} · ${esc(h.source)} · ${ago(h.ts)}</span>
        <button class="ghost" data-rtrollback="${esc(h.version)}">Restore</button></li>`).join("")}</ul>` : ""}
      <div class="actions"><button class="danger" data-rt="reset" ${busy ? "disabled" : ""}>Reset to defaults</button></div></details></div>`;
    return [["rt-head", head], ["rt-rooms", rooms], ["rt-recent", recent], ["rt-teach", teach], ["rt-tech", tech]];
  }

  _rtBind(root) {
    root.querySelector("#rt-settings")?.addEventListener("click", () => { this._rt.settingsOpen = !this._rt.settingsOpen; this._render(true); });
    root.querySelector("#rt-conf")?.addEventListener("change", (e) => this._rtControl("configure_decider", { min_confidence: Number(e.target.value) }));
    const wishes = root.querySelector("#rt-notes");
    wishes?.addEventListener("input", () => {
      this._rt.notes = wishes.value;
      const save = root.querySelector("#rt-notes-save");
      if (save) save.disabled = !!this._rt.pending || wishes.value === (this._rt.status?.decider?.notes ?? "");
    });
    root.querySelector("#rt-notes-save")?.addEventListener("click", () => this._rtControl("configure_decider", { notes: this._rt.notes ?? "" }));
    root.querySelectorAll("[data-rtreview]").forEach((b) => b.addEventListener("click", () => this._go("pending")));
    root.querySelector("#rt-enable")?.addEventListener("click", () => {
      const on = !this._rt.status?.enabled;
      this._rtNow((s) => { s.enabled = on; }, on ? "enable" : "disable");
    });
    root.querySelector("#rt-shadow")?.addEventListener("click", () => {
      const on = !this._rt.status?.shadow;
      this._rtNow((s) => { s.shadow = on; }, on ? "shadow_on" : "shadow_off");
    });
    root.querySelector("#rt-all")?.addEventListener("click", () => { this._rt.showAll = !this._rt.showAll; this._render(true); });
    root.querySelector("#rt-yaml-close")?.addEventListener("click", () => { this._rt.exportedYaml = null; this._render(true); });
    root.querySelector("#rt-home")?.addEventListener("change", (e) => this._rtNow((s) => { s.home_mode = e.target.value; }, "set_home_mode", { mode: e.target.value }));
    root.querySelectorAll("[data-rtdevice]").forEach((d) => d.addEventListener("change", () => this._rtNow(
      (s) => { (s.roots || []).filter((r) => r.target === d.dataset.rtdevice).forEach((r) => { r.mode = d.value; }); },
      "set_device_mode", { entity_id: d.dataset.rtdevice, mode: d.value })));
    root.querySelector("#rt-train")?.addEventListener("click", () => this._rtControl("train"));
    root.querySelectorAll("[data-rt]").forEach((b) => b.addEventListener("click", () => this._rtControl(b.dataset.rt)));
    root.querySelectorAll("[data-rthold]").forEach((b) => b.addEventListener("click", () => this._rtControl("clear_hold", { entity_id: b.dataset.rthold })));
    root.querySelectorAll("[data-rtroom]").forEach((b) => b.addEventListener("click", () => this._rtNow(
      (s) => { s.room_modes = { ...s.room_modes, [b.dataset.rtroom]: b.dataset.mode }; }, "set_room_mode", { area_id: b.dataset.rtroom, mode: b.dataset.mode })));
    root.querySelectorAll("[data-rtdomain]").forEach((b) => b.addEventListener("click", () => {
      const dom = b.dataset.rtdomain;
      const cur = new Set(this._rt.status?.live_domains || ["light"]);
      if (cur.has(dom)) cur.delete(dom); else cur.add(dom);
      this._rtNow((s) => { s.live_domains = Array.from(cur); }, "set_live_domains", { domains: Array.from(cur) });
    }));
    root.querySelector("#rt-takeover-toggle")?.addEventListener("click", () => {
      this._rt.takeoverOpen = !this._rt.takeoverOpen;
      this._render(true);
      if (this._rt.takeoverOpen && this._rt.candidates === null) this._rtControl("takeover_candidates");
    });
    root.querySelectorAll("[data-rtpreview]").forEach((b) => b.addEventListener("click", () => this._rtControl("takeover_preview", { automation: b.dataset.rtpreview })));
    root.querySelectorAll("[data-rttakeover]").forEach((b) => b.addEventListener("click", () => this._rtControl("takeover", { automation: b.dataset.rttakeover })));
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
    root.querySelector("#rt-area")?.addEventListener("change", (e) => { this._rt.area = e.target.value; });
    const req = root.querySelector("#rt-request");
    req?.addEventListener("input", () => {
      this._rt.request = req.value;
      const go = root.querySelector("#rt-propose");
      if (go) go.disabled = !!(this._rt.pending || this._rt.status?.busy) || !req.value.trim();
    });
    root.querySelector("#rt-propose")?.addEventListener("click", () => {
      const text = this._rt.request.trim();
      if (text) this._rtControl("propose", { request: text, use_dsl: true, ...(this._rt.area ? { area_id: this._rt.area } : {}) });
    });
  }

  /** The page frame: drawn once, so that nothing flashes or jumps when something changes. */
  _shell() {
    this.shadowRoot.innerHTML = `<style>${STYLE}</style>
      <div class="toolbar"><ha-menu-button></ha-menu-button><h1 class="title">Jarvis</h1></div>
      <main>
        <div data-key="tabs"></div>
        <div data-key="notices"></div>
        <div id="live"></div>
        <div id="tab-panel" role="tabpanel"></div>
      </main>
      <div id="toasts"></div>`;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    menu.hass = this._hass; menu.narrow = this._narrow;
    this._renderLive();
  }

  _tabsHtml() {
    const s = this._rt.status;
    const section = ["live", "ai"].includes(this._tab) ? this._tab : "pending";
    const n = this._items("pending").length;
    const tabs = [["pending", `Suggestions${n ? ` <span class="count">${n}</span>` : ""}`]];
    if (this._rt.available !== false || this._tab === "live") {
      tabs.push(["live", `Live control${s ? ` <span class="count ${s.enabled ? (s.shadow ? "shadow" : "on") : ""}">${s.enabled ? (s.shadow ? "shadow" : "on") : "off"}</span>` : ""}`]);
    }
    tabs.push(["ai", "AI models"]);
    return `<div class="tabs" role="tablist" aria-label="Jarvis">${tabs.map(([id, label]) => `<button id="tab-${id}" role="tab" aria-selected="${section === id}"
      tabindex="${section === id ? 0 : -1}" aria-controls="tab-panel" data-tab="${id}" class="${section === id ? "on" : ""}">${label}</button>`).join("")}</div>`;
  }

  _noticesHtml() {
    const d = this._data;
    return [
      this._loadError ? `<div class="error">Could not load the suggestions: ${esc(this._loadError)}</div>` : "",
      d?.source?.error && !d.source.connected ? `<div class="error">Connection to ${esc(d.source.label)}: ${esc(d.source.error)}</div>` : "",
      d?.last_error && this._tab !== "live" ? `<div class="error">The last analysis failed: ${esc(d.last_error)}</div>` : "",
      d && !this._aiConfigured(d) && this._tab === "pending" ? `<div class="result"><p><b>Connect an AI to get suggestions.</b> Jarvis writes automations and fixes, checked against your history.
        Use a model at home or in the cloud, and switch whenever you like.</p><button class="primary" data-aitab="1">Connect an AI</button></div>` : "",
    ].join("");
  }

  _render(force = false) {
    if (!this.shadowRoot.getElementById("tab-panel")) this._shell();
    const root = this.shadowRoot;
    const panel = root.getElementById("tab-panel");
    this._deferred = false;
    this._fill(root.querySelector('[data-key="tabs"]'), this._tabsHtml(), force);
    this._fill(root.querySelector('[data-key="notices"]'), this._noticesHtml(), force);
    panel.setAttribute("aria-labelledby", `tab-${["live", "ai"].includes(this._tab) ? this._tab : "pending"}`);
    const blocks = (this._tab === "live" ? this._rtBlocks() : this._tab === "ai" ? this._aiSection() : this._suggestionBlocks())
      .filter(([, html]) => html);
    const have = new Map(Array.from(panel.children).map((el) => [el.dataset.key, el]));
    const want = new Set(blocks.map(([key]) => key));
    have.forEach((el, key) => { if (!want.has(key)) el.remove(); });
    let next = panel.firstElementChild;
    for (const [key, html] of blocks) {
      let el = have.get(key);
      if (!el) {
        el = document.createElement("div");
        el.dataset.key = key;
      }
      if (el === next) next = next.nextElementSibling;
      else panel.insertBefore(el, next);
      this._fill(el, html, force);
    }
  }

  /** Draw one block, only when it changed, and put the cursor back where it was. */
  _fill(el, html, force) {
    if (el._html === html) return;
    const active = this.shadowRoot.activeElement;
    const inside = active && el.contains(active);
    if (inside && !force && active.matches("textarea, input:not([type=checkbox])")) {
      this._deferred = true;  // do not wipe what someone is typing; drawn again when they leave the field
      return;
    }
    // A list keeps the focus after a choice, so it only holds the block back while it may still be open.
    const wait = inside && !force && active.matches("select") ? 8000 - (Date.now() - this._listAt) : 0;
    if (wait > 0) {
      this._deferred = true;
      clearTimeout(this._listTimer);
      this._listTimer = setTimeout(() => { if (this._deferred) this._render(); }, wait);
      return;
    }
    const where = !inside ? null : active.id ? `#${CSS.escape(active.id)}`
      : Array.from(active.attributes).filter((a) => a.name.startsWith("data-")).map((a) => `[${a.name}="${CSS.escape(a.value)}"]`).join("");
    const cursor = inside && active.matches("textarea, input[type=text], input[type=search]") ? [active.selectionStart, active.selectionEnd] : null;
    el._html = html;
    el.innerHTML = html;
    this._bind(el);
    const again = where && el.querySelector(where);
    if (again) {
      again.focus({ preventScroll: true });
      if (cursor) again.setSelectionRange?.(...cursor);
    }
  }

  _go(tab) {
    this._tab = tab;
    this._render(true);
  }

  _bind(root) {
    root.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => this._go(b.dataset.tab)));
    root.querySelector("[role=tablist]")?.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!step) return;
      const tabs = Array.from(root.querySelectorAll("[role=tab]"));
      const to = tabs[(tabs.indexOf(e.target) + step + tabs.length) % tabs.length];
      this._go(to.dataset.tab);
      this.shadowRoot.getElementById(to.id)?.focus();
    });
    root.querySelectorAll("details[data-open]").forEach((d) => d.addEventListener("toggle", () => { this._open[d.dataset.open] = d.open; }));
    this._bindCardEvents(root);
    root.querySelector("#build-open")?.addEventListener("click", async () => {
      this._build.open = true; this._build.error = null;
      this._render(true);
      try { this._build.devices = await this._hass.callWS({ type: "automation_advisor/devices" }); }
      catch (e) { this._build.error = e.message || String(e); this._build.devices = []; }
      this._render(true);
    });
    root.querySelector("#build-close")?.addEventListener("click", () => { this._build.open = false; this._render(true); });
    root.querySelector("#build-notes-close")?.addEventListener("click", () => { this._build.notes = null; this._render(true); });
    root.querySelector("#build-device")?.addEventListener("change", (ev) => { this._build.device = ev.target.value; });
    const req = root.querySelector("#build-request");
    req?.addEventListener("input", () => {
      this._build.request = req.value;
      const go = root.querySelector("#build-go");
      if (go) go.disabled = this._build.busy || !req.value.trim();
    });
    root.querySelector("#build-go")?.addEventListener("click", () => this._askBuild());

    root.querySelector("#fix-open")?.addEventListener("click", async () => {
      this._fix.open = true; this._fix.error = null;
      this._render(true);
      try { this._fix.list = await this._hass.callWS({ type: "automation_advisor/automations" }); }
      catch (e) { this._fix.error = e.message || String(e); this._fix.list = []; }
      this._render(true);
    });
    root.querySelector("#fix-close")?.addEventListener("click", () => { this._fix.open = false; this._render(true); });
    root.querySelector("#fix-auto")?.addEventListener("change", (ev) => { this._fix.automation = ev.target.value; this._render(true); });
    const prob = root.querySelector("#fix-problem");
    prob?.addEventListener("input", () => {
      this._fix.problem = prob.value;
      const go = root.querySelector("#fix-go");
      if (go) go.disabled = this._fix.busy || !this._fix.automation || !prob.value.trim();
    });
    root.querySelector("#fix-go")?.addEventListener("click", () => this._askFix(this._fix.automation, this._fix.problem.trim()));
    this._rtBind(root);
    this._aiBind(root);
  }
}

customElements.define("automation-advisor-panel", AutomationAdvisorPanel);
