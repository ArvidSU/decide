"use strict";

// ------------------------------------------------------------------ state

// A link like http://server:8787/#token=… logs this browser in (the hash never reaches the server).
if (location.hash.startsWith("#token=")) {
  const t = decodeURIComponent(location.hash.slice(7)).trim();
  if (validToken(t)) storage("token", t);
  history.replaceState(null, "", location.pathname + location.search);
}

const S = {
  config: null,
  token: validToken(storage("token")) ? storage("token") : "",  // a bad saved token would break every request
  status: storage("status") || "open",
  space: storage("space") || "",   // "" = every space this token sees
  q: "",
  listTags: (storage("listTags") || "").split(",").filter(Boolean), // the sidebar shows only decisions with any of these
  listNotTags: (storage("listNotTags") || "").split(",").filter(Boolean), // ...and none with any of these
  listInherit: storage("listInherit") !== "0", // ...counting the tags of the goals they're toward
  list: [],
  counts: {},
  d: null,            // current decision
  events: [],
  deliveries: [],
  cursor: 0,
  selection: new Set(),
  allowing: new Set(), // what the next resolve also allows its session: ids of permission requests
  silenced: new Set(), // listener ids the next resolve won't notify ("resumer", "poll:<actor>", webhook id)
  focus: -1,
  editing: false,
  notes: {},          // unsent reason per decision id
  optionDrafts: {},   // unsent own option per decision id
  stale: false,       // a live update arrived while you were typing; applied when you leave the field
  ui: {},             // per-decision UI state: filters, view, sort, keepUnknown, text
  goals: [],          // every goal this token sees, with what each serves
  goal: null,         // current goal page, with its events and its part of the map
  goalEvents: [],
  goalGraph: null,
  mapUnfolded: new Set(),  // "G-3:open" / "G-3:settled": parts of goals' cards on the map the user unfolded
  goalResumer: null,  // the resumer on the machine that runs the goal's proof
  editingGoal: false,
  addingTag: false,
  feedback: [],       // what agents sent about Decisions itself
  feedbackAsks: [],   // the sessions most recently asked for it
  feedbackStatus: "open",
  session: null,      // the session page: one agent session's summary and history
  sessions: [],       // the sessions page
};

// It goes in the Authorization header, which fetch() refuses outright if it has spaces or non-ASCII.
function validToken(t) {
  return /^[!-~]+$/.test(t || "");
}

function storage(key, value) {
  try {
    if (value === undefined) return localStorage.getItem("decisions." + key);
    if (value === null) localStorage.removeItem("decisions." + key);
    else localStorage.setItem("decisions." + key, value);
  } catch { return null; }
}

function ui() {
  const id = S.d.id;
  if (!S.ui[id]) {
    let saved = {};
    try { saved = JSON.parse(storage("ui." + id) || "{}"); } catch {}
    S.ui[id] = { filters: {}, view: null, sort: null, keepUnknown: true, text: "", ...saved };
  }
  return S.ui[id];
}
function saveUi() { storage("ui." + S.d.id, JSON.stringify(ui())); }

// ------------------------------------------------------------------ icons

// Stroke icons on a 24px grid (Lucide-style). icon(name, size) returns inline SVG.
const ICONS = {
  settings: '<path d="M12.2 2h-.4a2 2 0 0 0-2 2v.2a2 2 0 0 1-1 1.7l-.4.3a2 2 0 0 1-2 0l-.2-.1a2 2 0 0 0-2.7.7l-.2.4a2 2 0 0 0 .7 2.7l.2.1a2 2 0 0 1 1 1.7v.6a2 2 0 0 1-1 1.7l-.2.1a2 2 0 0 0-.7 2.7l.2.4a2 2 0 0 0 2.7.7l.2-.1a2 2 0 0 1 2 0l.4.3a2 2 0 0 1 1 1.7v.2a2 2 0 0 0 2 2h.4a2 2 0 0 0 2-2v-.2a2 2 0 0 1 1-1.7l.4-.3a2 2 0 0 1 2 0l.2.1a2 2 0 0 0 2.7-.7l.2-.4a2 2 0 0 0-.7-2.7l-.2-.1a2 2 0 0 1-1-1.7v-.6a2 2 0 0 1 1-1.7l.2-.1a2 2 0 0 0 .7-2.7l-.2-.4a2 2 0 0 0-2.7-.7l-.2.1a2 2 0 0 1-2 0l-.4-.3a2 2 0 0 1-1-1.7V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
  copy: '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  x: '<path d="M18 6 6 18M6 6l12 12"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  "check-circle": '<circle cx="12" cy="12" r="9"/><path d="m8.5 12 2.5 2.5 4.5-5"/>',
  external: '<path d="M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
  pencil: '<path d="M17 3a2.8 2.8 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5z"/>',
  flag: '<path d="M5 21V4M5 4h13l-3 4.5 3 4.5H5"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  ban: '<circle cx="12" cy="12" r="9"/><path d="m5.7 5.7 12.6 12.6"/>',
  rotate: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
  sparkle: '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/>',
  message: '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  minus: '<path d="M5 12h14"/>',
  fit: '<path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/>',
  help: '<circle cx="12" cy="12" r="9"/><path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3M12 17h.01"/>',
  send: '<path d="m22 2-7 20-4-9-9-4z"/><path d="M22 2 11 13"/>',
  eye: '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  "eye-off": '<path d="M10.6 5.1A10.4 10.4 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-2.2 3.2M6.6 6.6A17 17 0 0 0 2 12s3.5 7 10 7a9.7 9.7 0 0 0 5.4-1.6"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/><path d="M2 2l20 20"/>',
  inbox: '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/>',
  layers: '<path d="m12 2 10 5-10 5L2 7z"/><path d="m2 17 10 5 10-5M2 12l10 5 10-5"/>',
  table: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M9 3v18"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
  menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
  "arrow-right": '<path d="M5 12h14M13 5l7 7-7 7"/>',
  "arrow-up": '<path d="M12 19V5M5 12l7-7 7 7"/>',
  "arrow-down": '<path d="M12 5v14M19 12l-7 7-7-7"/>',
  filter: '<path d="M22 3H2l8 9.5V19l4 2v-8.5z"/>',
  link: '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>',
  terminal: '<path d="m4 17 6-6-6-6M12 19h8"/>',
  shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/>',
  webhook: '<path d="M18 16.98h-5.99c-1.1 0-1.95.94-2.48 1.9A4 4 0 0 1 2 17c.01-.7.2-1.4.57-2"/><path d="m6 17 3.13-5.78c.53-.97.1-2.18-.5-3.1a4 4 0 1 1 6.89-4.06"/><path d="m12 6 3.13 5.73C15.66 12.7 16.9 13 18 13a4 4 0 0 1 0 8"/>',
  undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>',
  chevron: '<path d="m9 18 6-6-6-6"/>',
  "chevron-down": '<path d="m6 9 6 6 6-6"/>',
  sort: '<path d="m7 15 5 5 5-5M7 9l5-5 5 5"/>',
  wifi: '<path d="M12 20h.01M8.5 16.4a5 5 0 0 1 7 0M5 12.9a10 10 0 0 1 14 0M2 9.3a15 15 0 0 1 20 0"/>',
  play: '<path d="m6 3 14 9-14 9z"/>',
  key: '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
  lock: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
  unlock: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.8-1.3"/>',
  target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
  ticket: '<path d="M2 9a3 3 0 0 1 0 6v2a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-2a3 3 0 0 1 0-6V7a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2Z"/><path d="M13 5v2M13 11v2M13 17v2"/>',
  map: '<rect x="9" y="2" width="6" height="5" rx="1"/><rect x="2" y="17" width="6" height="5" rx="1"/><rect x="16" y="17" width="6" height="5" rx="1"/><path d="M12 7v5M5 17v-2.5A2.5 2.5 0 0 1 7.5 12h9a2.5 2.5 0 0 1 2.5 2.5V17"/>',
};
const icon = (name, size = 16) =>
  `<svg class="i" viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ""}</svg>`;

// Linear-style status glyph for a decision: open (ring, tinted by urgency), resolved, cancelled, expired.
function statusIcon(d, size = 14) {
  const u = urgency(d);
  const g = {
    open: `<circle cx="8" cy="8" r="5.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-dasharray="${u ? "none" : "2.6 1.7"}"/>${u ? `<circle cx="8" cy="8" r="2.4" fill="currentColor"/>` : ""}`,
    resolved: `<circle cx="8" cy="8" r="6.5" fill="currentColor"/><path d="m5.2 8.2 1.9 1.9 3.8-4" fill="none" stroke="var(--panel)" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>`,
    cancelled: `<circle cx="8" cy="8" r="6.5" fill="currentColor"/><path d="m5.6 5.6 4.8 4.8m0-4.8-4.8 4.8" fill="none" stroke="var(--panel)" stroke-width="1.6" stroke-linecap="round"/>`,
    expired: `<circle cx="8" cy="8" r="6.5" fill="currentColor"/><path d="M8 4.8V8l2 1.3" fill="none" stroke="var(--panel)" stroke-width="1.6" stroke-linecap="round"/>`,
  }[d.status] || "";
  return `<svg class="si ${d.status} ${u} ${isWaiting(d) ? "waiting" : ""}" viewBox="0 0 16 16" width="${size}" height="${size}" aria-label="${esc(d.status)}">${g}</svg>`;
}

// ------------------------------------------------------------------ helpers

const $ = (sel, root = document) => root.querySelector(sel);
// Focus is in a text field (not a checkbox or radio), so single-key shortcuts and live re-renders hold off.
const isTyping = (el = document.activeElement) =>
  !!el && (el.tagName === "TEXTAREA" || el.tagName === "SELECT" || (el.tagName === "INPUT" && !["checkbox", "radio", "button", "submit"].includes(el.type)));
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

let tokenAsk = null;
async function api(method, path, body, signal) {
  // A header holds bytes: a name outside latin-1 goes as UTF-8, or fetch would refuse to send anything.
  const actor = String.fromCharCode(...new TextEncoder().encode(S.config?.owner || "me"));
  const headers = { "Content-Type": "application/json", "X-Actor": actor };
  if (S.token) headers.Authorization = "Bearer " + S.token;
  const res = await fetch(path, { method, headers, signal, body: body === undefined ? undefined : JSON.stringify(body) });
  if (res.status === 401) {
    // Requests fired together share one sign-in dialog.
    tokenAsk ||= (async () => {
      let msg = "<p>This decisions server needs its API token.</p>";
      for (;;) {
        const t = await ask({ title: "Sign in", body: msg, field: "Token", type: "password", ok: "Sign in", cancel: "" });
        if (!t || validToken(t)) return t;
        msg = `<p class="dialog-error">That isn't a token: tokens have no spaces or non-ASCII characters.</p>`;
      }
    })().finally(() => (tokenAsk = null));
    const t = await tokenAsk;
    if (t) { S.token = t; storage("token", t); return api(method, path, body); }
    throw new Error("unauthorized");
  }
  const text = await res.text();
  const data = text && (res.headers.get("content-type") || "").includes("json") ? JSON.parse(text) : text;
  if (!res.ok) throw new Error(data?.error || res.statusText);
  return data;
}

function ago(iso) {
  if (!iso) return "";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 45) return "just now";
  if (s < 3600) return Math.round(s / 60) + "m ago";
  if (s < 86400) return Math.round(s / 3600) + "h ago";
  if (s < 86400 * 30) return Math.round(s / 86400) + "d ago";
  return new Date(iso).toLocaleDateString();
}
const fullTime = (iso) => iso ? new Date(iso).toLocaleString() : "";
const whenTime = (iso) => new Date(iso).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

// Time left until an ISO timestamp, coarse: "3d 4h", "5h 12m", "12m", "<1m", or "now" once it has passed.
function until(iso) {
  const s = (new Date(iso).getTime() - Date.now()) / 1000;
  if (s <= 0) return "now";
  if (s < 60) return "<1m";
  if (s >= 86400) return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
  if (s >= 3600) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 60)}m`;
}
// How pressing an open decision's deadline is: "urgent" under 6h, "soon" under a day.
function urgency(d) {
  if (d.status !== "open" || !d.due_at || isWaiting(d)) return "";
  const s = (new Date(d.due_at).getTime() - Date.now()) / 1000;
  return s < 6 * 3600 ? "urgent" : s < 86400 ? "soon" : "";
}
const isHigh = (d) => d.priority === "high";
// How much it matters comes before how soon: high priority first, then the nearest deadline.
const byImportance = (a, b) => isHigh(b) - isHigh(a) || (a.due_at || "9999").localeCompare(b.due_at || "9999");
// Waiting on another open decision: it can't be decided, or expire, until that one is. Not your concern yet.
const isWaiting = (d) => d.status === "open" && !!d.waiting_on?.length;
const actionable = (d) => d.status === "open" && !isWaiting(d);
// A decision that's made, whose session has since asked to be allowed more. An open one asks along with the choice.
const asksMore = (d) => d.status === "resolved" && !!d.permission_asks?.length;
// What a goal's proof waits on you for, as a decision does: "agree" (you haven't agreed on it, or it changed since
// you did), "rerun" (its run was started and never reported back: "Run again"), "judge" (a judged proof's
// result waits for your verdict), "pause" (an agent asks to pause the standard for a time), "permissions" (a session
// asks to be allowed more), or "" for nothing.
function proofWaiting(g) {
  const p = g.proof, more = g.permission_asks?.length ? "permissions" : "";
  if (g.status !== "active") return "";
  // Without a check agreed on, only a pause in effect can be given another end.
  if (!p) return g.standard?.paused && g.standard.pause_asked ? "pause" : more;
  // You said it's the wrong proof: the agent proposes it anew before there's anything to agree on.
  return p.awaiting_verdict ? "judge" : !p.agreed ? (p.wrong_proof ? more : "agree") : p.ready && !p.busy && !p.proved ? "rerun" : g.standard?.pause_asked ? "pause" : more;
}
const proofSince = (g) => ({ agree: g.proof?.proposed_at, judge: g.proof?.verdict_since, pause: g.standard?.pause_asked?.at, permissions: g.permission_asks?.[0]?.asked_at }[proofWaiting(g)] || g.proof.ready_at);
const byProofSince = (a, b) => proofSince(a).localeCompare(proofSince(b));
const PROOF_WAITING = { agree: "proof to agree on", rerun: "proof never reported back", judge: "waiting for your verdict", pause: "pause to agree to", permissions: "asks for more" };
const PROOF_ATTENTION = {
  agree: ["Proof to agree on", "The agent starts once you agree on how the goal is proved"],
  rerun: ["No answer from a proof", "Its run never reported back: run it again"],
  judge: ["Verdict to give", "Look at the result and say whether it's what you agreed on"],
  pause: ["Pause to agree to", "An agent asks to pause the standard for a time: it wouldn't be checked until then"],
  permissions: ["More to allow", "A session that runs unattended asks for more than you agreed to"],
};

// Errors stay until dismissed; actions are [{label, run}] (`undo` is shorthand for one "Undo" action).
let toastTimer;
function toast(msg, { undo, undoLabel, actions = [], error, info } = {}) {
  const el = $("#toast");
  if (undo) actions = [{ label: undoLabel || "Undo", run: undo }, ...actions];
  el.className = "toast" + (error ? " error" : "");
  el.setAttribute("role", error ? "alert" : "status");
  el.innerHTML = `<span class="msg">${icon(error ? "ban" : info ? "help" : "check", 15)}${esc(msg)}</span>` +
    actions.map((a, i) => `<button data-i="${i}">${esc(a.label)}</button>`).join("") +
    (error ? `<button data-close aria-label="Dismiss">${icon("x", 15)}</button>` : "");
  el.hidden = false;
  el.querySelectorAll("button[data-i]").forEach((b) => (b.onclick = () => { el.hidden = true; actions[b.dataset.i].run(); }));
  const close = el.querySelector("[data-close]");
  if (close) close.onclick = () => (el.hidden = true);
  clearTimeout(toastTimer);
  if (!error) toastTimer = setTimeout(() => (el.hidden = true), actions.length ? 7000 : 2600);
}
const fail = (e) => toast(e.message || String(e), { error: true });

// In-page replacement for prompt()/confirm(). Resolves to the field's text ("" without a field),
// or null when dismissed. `body` is HTML. With `choices` ([{value, label}]) the field is a select.
// With `multiline` it is a textarea, where Enter starts a new line and ⌘↵ confirms. `fields`
// ([{name, label, value, placeholder, type, multiline, required, choices, suggest, hint}]) asks for several, and resolves
// to {name: text}; `choices` can be a function of the other fields' values, and `suggest` is a list to pick text from.
// `onDraft` then gets that on every edit, for a caller that keeps what was typed when the dialog is dismissed.
function ask({ title, body = "", field, value = "", placeholder = "", type = "text", multiline = false, fields, onDraft, ok = "OK", cancel = "Cancel", danger = false, choices }) {
  const single = !fields;
  if (single) fields = field !== undefined ? [{ name: "v", label: field, value, placeholder, type, multiline, choices }] : [];
  const long = fields.some((f) => f.multiline);
  const optionsOf = (f, now) => (typeof f.choices === "function" ? f.choices(now) : f.choices)
    .map((c) => `<option value="${esc(c.value)}" ${c.value === now[f.name] ? "selected" : ""}>${esc(c.label)}</option>`).join("");
  const control = (f) => {
    const attrs = `class="input" name="${esc(f.name)}" placeholder="${esc(f.placeholder || "")}" ${f.required ? "required" : ""} ${f.pattern ? `pattern="${esc(f.pattern)}" title="${esc(f.title || "")}" autocapitalize="none" autocorrect="off" spellcheck="false"` : ""} ${f.suggest?.length ? `list="dlg-${esc(f.name)}"` : ""}`;
    if (f.choices) return `<select class="input" name="${esc(f.name)}">${optionsOf(f, Object.fromEntries(fields.map((x) => [x.name, x.value])))}</select>`;
    if (f.multiline) return `<textarea ${attrs} rows="6">${esc(f.value || "")}</textarea>`;
    return `<input ${attrs} type="${f.type || "text"}" value="${esc(f.value || "")}" autocomplete="off">${f.suggest?.length ? `<datalist id="dlg-${esc(f.name)}">${f.suggest.map((x) => `<option value="${esc(x)}"></option>`).join("")}</datalist>` : ""}`;
  };
  return new Promise((done) => {
    const dlg = document.createElement("dialog");
    dlg.className = `dialog ${long ? "wide" : ""}`;
    dlg.setAttribute("aria-labelledby", "dlg-title");
    dlg.innerHTML = `<form method="dialog">
      <h3 id="dlg-title">${esc(title)}</h3>
      ${body ? `<div class="dialog-body">${body}</div>` : ""}
      ${fields.map((f) => `<label class="dialog-field">${esc(f.label)}${control(f)}${f.hint ? `<span class="field-hint">${f.hint}</span>` : ""}</label>`).join("")}
      <div class="dialog-actions">
        ${cancel ? `<button type="button" class="btn" data-close>${esc(cancel)}</button>` : ""}
        <button class="btn ${danger ? "danger-fill" : "primary"}" value="ok" ${long ? `aria-keyshortcuts="Meta+Enter Control+Enter"` : ""}>${esc(ok)}${long ? `<span class="kbd" aria-hidden="true">⌘↵</span>` : ""}</button></div>
    </form>`;
    document.body.append(dlg);
    const form = dlg.querySelector("form");
    const text = (f) => form.elements[f.name].value.trim();
    const values = () => Object.fromEntries(fields.map((f) => [f.name, text(f)]));
    if (onDraft) form.addEventListener("input", () => onDraft(values()));
    form.addEventListener("change", (e) => fields.filter((f) => typeof f.choices === "function" && f.name !== e.target.name)
      .forEach((f) => { form.elements[f.name].innerHTML = optionsOf(f, values()); }));
    const input = dlg.querySelector("input, select, textarea");
    dlg.querySelector("[data-close]")?.addEventListener("click", () => dlg.close());
    if (long) dlg.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); form.requestSubmit(form.querySelector('[value="ok"]')); }
    });
    dlg.addEventListener("close", () => {
      done(dlg.returnValue !== "ok" ? null : !single ? values() : fields.length ? text(fields[0]) : "");
      dlg.remove();
    });
    dlg.showModal();
    if (input) { input.focus(); input.select?.(); }
  });
}
const dialogOpen = () => !!document.querySelector("dialog[open]");

async function copy(text, what) {
  try { await navigator.clipboard.writeText(text); toast(`Copied ${what}`); }
  catch { await ask({ title: `Copy ${what}`, field: "The browser blocked the clipboard. Copy it from here:", value: text, ok: "Done", cancel: "" }); }
}

// The parts of a decision's markdown summary (FIELDS in markdown.py), as the export dialog offers them.
const EXPORT_FIELDS = [
  ["ref", "ID and link to the app"],
  ["title", "Title"],
  ["status", "Status, source and dates"],
  ["relations", "Goals and dependencies"],
  ["context", "Context"],
  ["outcome", "What was decided, and why"],
  ["options", "Options table"],
  ["descriptions", "Option descriptions"],
  ["links", "Issues and links"],
];

// Pick the parts, see the markdown, then copy or download it. The choice is remembered for the next export.
function exportDecision(d) {
  const all = EXPORT_FIELDS.map(([key]) => key);
  const saved = storage("export");
  const on = new Set(saved === null ? all : saved.split(",").filter((k) => all.includes(k)));
  const dlg = document.createElement("dialog");
  dlg.className = "dialog wide";
  dlg.setAttribute("aria-labelledby", "dlg-title");
  dlg.innerHTML = `<form method="dialog">
    <h3 id="dlg-title">Export ${esc(d.id)} as markdown</h3>
    <div class="dialog-body"><p>Choose what goes in, e.g. for someone who can't open the app.</p></div>
    <div class="export-fields">${EXPORT_FIELDS.map(([key, label]) =>
      `<label class="check-label"><input type="checkbox" name="${key}" ${on.has(key) ? "checked" : ""}>${esc(label)}</label>`).join("")}</div>
    <pre class="export-preview" aria-label="Preview" tabindex="0"></pre>
    <div class="dialog-actions">
      <button type="button" class="btn" data-close>Close</button>
      <button type="button" class="btn" data-download>Download .md</button>
      <button type="button" class="btn primary" data-copy>${icon("copy", 15)}Copy</button></div>
  </form>`;
  document.body.append(dlg);
  const pre = dlg.querySelector("pre");
  const buttons = dlg.querySelectorAll("[data-download], [data-copy]");
  let text = "", latest = 0;
  const refresh = async () => {
    const include = all.filter((k) => dlg.querySelector(`[name="${k}"]`).checked);
    storage("export", include.join(","));
    const turn = ++latest;
    buttons.forEach((b) => (b.disabled = true));
    if (!include.length) { text = ""; pre.textContent = "Nothing chosen."; return; }
    try {
      const out = await api("GET", `/api/decisions/${d.id}/markdown?include=${include.join(",")}`);
      if (turn !== latest) return;
      text = out;
      pre.textContent = text;
      buttons.forEach((b) => (b.disabled = false));
    } catch (err) { if (turn === latest) pre.textContent = err.message || String(err); }
  };
  dlg.querySelector(".export-fields").addEventListener("change", refresh);
  dlg.querySelector("[data-close]").addEventListener("click", () => dlg.close());
  dlg.querySelector("[data-copy]").addEventListener("click", async () => { dlg.close(); await copy(text, "markdown"); });
  dlg.querySelector("[data-download]").addEventListener("click", () => {
    const slug = d.title.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-|-$/g, "").slice(0, 60);
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([text], { type: "text/markdown" }));
    link.download = `${d.id}${slug ? "-" + slug : ""}.md`;
    link.click();
    URL.revokeObjectURL(link.href);
    dlg.close();
    toast(`Downloaded ${link.download}`);
  });
  dlg.addEventListener("close", () => dlg.remove());
  dlg.showModal();
  refresh();
}

// The markdown the GUI renders: paragraphs (a single newline is a line break), # headings, - * + and 1. lists
// (nested by indent), > quotes, ``` fences, --- rules and GFM pipe tables; inline code, **bold**, *italic* and links.
// Blocks are read line by line, so a list, heading, quote or table doesn't need a blank line before it.
// With `visual`, ![caption](path) is what visual(path, caption) makes of it (null leaves it as it's written).
function md(src, visual) {
  if (!src) return "";
  const blocks = [];
  const unesc = (t) => t.replace(/&(amp|lt|gt|quot|#39);/g, (_, c) => ({ amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" }[c]));
  // Code spans, and then images, are set aside before emphasis and links, so a * or URL inside one stays literal.
  const inline = (t) => {
    const spans = [];
    const keep = (html) => { spans.push(html); return `\u0001${spans.length - 1}\u0001`; };
    return esc(t)
      .replace(/(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)/g, (_, ticks, code) =>
        keep(`<code>${/^ .*[^ ].* $/.test(code) ? code.slice(1, -1) : code}</code>`))
      .replace(/!\[([^\]]*)\]\(([^)\s\u0001]+)\)/g, (m, alt, path) => {
        const html = visual?.(unesc(path), unesc(alt));
        return html == null ? m : keep(html);
      })
      // An image from elsewhere isn't loaded: it's a link to it.
      .replace(/!\[\]\((https?:\/\/[^)\s\u0001]+)\)/g, "$1")
      .replace(/!(?=\[[^\]]+\]\(https?:\/\/)/g, "")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s\u0001]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
      .replace(/(^|[\s(])(https?:\/\/[^\s<)\u0001]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>')
      .replace(/\u0001(\d+)\u0001/g, (_, i) => spans[+i]);
  };
  // A GFM pipe table: a header row, a delimiter row like |---|:--:| with as many cells, then rows.
  // An escaped \| is a literal pipe; the delimiter row's colons set each column's alignment.
  const cells = (l) => l.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
  const isDelim = (l) => /\|/.test(l) && cells(l).every((c) => /^:?-+:?$/.test(c));
  const table = (rows) => {
    const align = cells(rows[1]).map((c) => c.endsWith(":") ? (c.startsWith(":") ? "center" : "right") : c.startsWith(":") ? "left" : "");
    const row = (l, tag) => "<tr>" + align.map((a, i) => `<${tag}${a ? ` style="text-align:${a}"` : ""}>${inline(cells(l)[i] ?? "")}</${tag}>`).join("") + "</tr>";
    return `<div class="md-table"><table><thead>${row(rows[0], "th")}</thead><tbody>${rows.slice(2).map((l) => row(l, "td")).join("")}</tbody></table></div>`;
  };
  const BLANK = /^\s*$/, CODE = /^ *\u0000(\d+)\u0000\s*$/, HEAD = /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/;
  const QUOTE = /^ {0,3}> ?/, ITEM = /^( *)([-*+]|\d{1,9}[.)])( +)(.*)$/, RULE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
  const indent = (l) => l.match(/^ */)[0].length;
  const render = (text) => {
    // A fence opens and closes only at the start of a line, as in CommonMark: ``` inside a line is a code span.
    // It keeps its indent, so a fence inside a list item stays in the item.
    text = text.replace(/^( *)(`{3,})[^`\n]*\n([\s\S]*?)^ *\2`*[ \t]*$/gm, (_, ind, fence, code) => {
      blocks.push(code.replace(new RegExp(`^ {0,${ind.length}}`, "gm"), ""));
      return `${ind}\u0000${blocks.length - 1}\u0000`;
    });
    const lines = text.split("\n");
    const tableAt = (k) => k + 1 < lines.length && /\|/.test(lines[k]) && isDelim(lines[k + 1]) && cells(lines[k]).length === cells(lines[k + 1]).length;
    // Whether line k starts a block, so it ends a paragraph. Only a list starting at 1 interrupts one, as in CommonMark.
    const starts = (k) => {
      const l = lines[k], item = l.match(ITEM);
      return CODE.test(l) || HEAD.test(l) || QUOTE.test(l) || RULE.test(l) || tableAt(k) || (item && (!/\d/.test(item[2]) || parseInt(item[2]) === 1));
    };
    let out = "", i = 0;
    while (i < lines.length) {
      const l = lines[i];
      let m;
      if (BLANK.test(l)) { i++; continue; }
      if ((m = l.match(CODE))) { out += `<pre>${esc(blocks[+m[1]])}</pre>`; i++; continue; }
      if (RULE.test(l)) { out += "<hr>"; i++; continue; }
      // # is the largest heading inside a page that already has its own title, so it's an <h3>.
      if ((m = l.match(HEAD))) { const h = `h${Math.min(m[1].length + 2, 6)}`; out += `<${h} class="md-h">${inline(m[2])}</${h}>`; i++; continue; }
      if (QUOTE.test(l)) {
        const quoted = [];
        while (i < lines.length && QUOTE.test(lines[i])) quoted.push(lines[i++].replace(QUOTE, ""));
        out += `<blockquote>${render(quoted.join("\n"))}</blockquote>`;
        continue;
      }
      if ((m = l.match(ITEM))) {
        // Items at the first item's indent, of the same kind; deeper lines belong to the item before them.
        const base = m[1].length, ordered = /\d/.test(m[2]), first = ordered ? parseInt(m[2]) : 1, items = [];
        const sibling = (k) => { const n = k < lines.length && lines[k].match(ITEM); return n && n[1].length >= base && n[1].length < base + 2 && /\d/.test(n[2]) === ordered; };
        while (true) {
          const it = lines[i].match(ITEM), width = it[1].length + it[2].length + (it[3].length > 4 ? 1 : it[3].length);
          const inside = Math.min(width, base + 2), body = [it[4]];
          i++;
          while (i < lines.length) {
            if (BLANK.test(lines[i])) {
              let j = i;
              while (j < lines.length && BLANK.test(lines[j])) j++;
              if (j === lines.length || indent(lines[j]) < inside) break;
              while (i < j) { body.push(""); i++; }
            } else if (indent(lines[i]) >= inside) body.push(lines[i++].replace(new RegExp(`^ {0,${width}}`), ""));
            else if (!starts(i) && !ITEM.test(lines[i]) && !BLANK.test(body[body.length - 1])) body.push(lines[i++].trim()); // lazy continuation
            else break;
          }
          // A one-paragraph item isn't wrapped in <p>.
          items.push(`<li>${render(body.join("\n")).replace(/^<p>([\s\S]*?)<\/p>/, "$1")}</li>`);
          let j = i;
          while (j < lines.length && BLANK.test(lines[j])) j++;
          if (!sibling(j)) break;
          i = j;
        }
        out += ordered ? `<ol${first !== 1 ? ` start="${first}"` : ""}>${items.join("")}</ol>` : `<ul>${items.join("")}</ul>`;
        continue;
      }
      if (tableAt(i)) {
        const rows = [lines[i], lines[i + 1]];
        i += 2;
        while (i < lines.length && !BLANK.test(lines[i]) && !starts(i)) rows.push(lines[i++]);
        out += table(rows);
        continue;
      }
      const para = [l.trim()];
      i++;
      while (i < lines.length && !BLANK.test(lines[i]) && !starts(i)) para.push(lines[i++].trim());
      out += `<p>${para.map(inline).join("<br>")}</p>`;
    }
    return out;
  };
  return render(src);
}

// ------------------------------------------------------------------ attributes & filtering

function attrKeys(d) {
  const keys = new Set(Object.keys(d.attribute_defs));
  for (const o of d.options) for (const k of Object.keys(o.attributes)) keys.add(k);
  for (const o of d.options) for (const [k, m] of Object.entries(o.attribute_meta)) if (m.unknown) keys.add(k);
  return [...keys];
}

function attrMeta(d, key) {
  const def = d.attribute_defs[key] || {};
  const values = d.options.map((o) => o.attributes[key]).filter((v) => v !== null && v !== undefined);
  let type = def.type;
  if (!type) {
    if (!values.length) type = "text";
    else if (values.every((v) => typeof v === "number")) type = "number";
    else if (values.every((v) => typeof v === "boolean")) type = "boolean";
    else if (values.every((v) => Array.isArray(v))) type = "tags";
    else if (values.every((v) => typeof v === "string")) {
      const distinct = new Set(values);
      if (values.every((v) => /^https?:\/\//.test(v))) type = "url";
      else if (distinct.size <= 12 && (distinct.size < values.length || distinct.size <= 6)) type = "enum";
      else type = "text";
    } else type = "text";
  }
  const distinct = [...new Set(values.flatMap((v) => (Array.isArray(v) ? v : [v])).map(String))].sort();
  const nums = values.filter((v) => typeof v === "number");
  return {
    key, type, def,
    // Short keys are usually acronyms: "sso" reads as "SSO".
    label: def.label || (key.length <= 3 ? key.toUpperCase() : key.replace(/[_-]+/g, " ").replace(/^./, (c) => c.toUpperCase())),
    unit: def.unit || "",
    better: def.better,
    requested: !!def.requested,
    distinct,
    min: nums.length ? Math.min(...nums) : null,
    max: nums.length ? Math.max(...nums) : null,
  };
}

// Whether the requester was asked for this value and hasn't answered yet.
const asked = (o, key) => S.d.status === "open" && !!S.d.pending_attribute_requests[key]?.missing.includes(o.id);

function filterActive(f) {
  if (!f) return false;
  return (f.min !== undefined && f.min !== "") || (f.max !== undefined && f.max !== "") ||
    (f.bool && f.bool !== "any") || (f.set && f.set.length) || (f.text && f.text.trim());
}

function passes(o, metas) {
  const u = ui();
  if (u.text.trim()) {
    const hay = [o.label, o.description, ...Object.values(o.attributes).map((v) => JSON.stringify(v))].join(" ").toLowerCase();
    if (!u.text.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w))) return false;
  }
  for (const m of metas) {
    const f = u.filters[m.key];
    if (!filterActive(f)) continue;
    const v = o.attributes[m.key];
    if (v === null || v === undefined) { if (!u.keepUnknown && !asked(o, m.key)) return false; continue; }
    if (f.min !== undefined && f.min !== "" && !(Number(v) >= Number(f.min))) return false;
    if (f.max !== undefined && f.max !== "" && !(Number(v) <= Number(f.max))) return false;
    if (f.bool && f.bool !== "any" && Boolean(v) !== (f.bool === "yes")) return false;
    if (f.set && f.set.length) {
      const vals = (Array.isArray(v) ? v : [v]).map(String);
      if (!vals.some((x) => f.set.includes(x))) return false;
    }
    if (f.text && f.text.trim() && !JSON.stringify(v).toLowerCase().includes(f.text.trim().toLowerCase())) return false;
  }
  return true;
}

function describeFilters(metas) {
  const u = ui();
  const parts = [];
  if (u.text.trim()) parts.push(`matches "${u.text.trim()}"`);
  for (const m of metas) {
    const f = u.filters[m.key];
    if (!filterActive(f)) continue;
    if (f.min !== undefined && f.min !== "") parts.push(`${m.label} ≥ ${f.min}${m.unit ? " " + m.unit : ""}`);
    if (f.max !== undefined && f.max !== "") parts.push(`${m.label} ≤ ${f.max}${m.unit ? " " + m.unit : ""}`);
    if (f.bool && f.bool !== "any") parts.push(`${m.label} = ${f.bool}`);
    if (f.set && f.set.length) parts.push(`${m.label} ∈ {${f.set.join(", ")}}`);
    if (f.text && f.text.trim()) parts.push(`${m.label} contains "${f.text.trim()}"`);
  }
  return parts.join(", ");
}

function partition() {
  const d = S.d;
  const metas = attrKeys(d).map((k) => attrMeta(d, k));
  const active = d.options.filter((o) => !o.excluded);
  let visible = active.filter((o) => passes(o, metas));
  const filtered = active.filter((o) => !visible.includes(o));
  const excluded = d.options.filter((o) => o.excluded);
  const sort = ui().sort;
  if (sort) {
    const val = (o) => (sort.key === "__label" ? o.label.toLowerCase() : o.attributes[sort.key]);
    visible = [...visible].sort((a, b) => {
      const x = val(a), y = val(b);
      if (x == null && y == null) return 0;
      if (x == null) return 1;
      if (y == null) return -1;
      const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true });
      return sort.dir === "desc" ? -c : c;
    });
  }
  const best = {};
  for (const m of metas) {
    if (m.type !== "number" || !m.better) continue;
    const nums = visible.map((o) => o.attributes[m.key]).filter((v) => typeof v === "number");
    if (nums.length > 1) best[m.key] = m.better === "lower" ? Math.min(...nums) : Math.max(...nums);
  }
  return { metas, visible, filtered, excluded, best };
}

// Wraps a value with its provenance (estimate / source / note) from option.attribute_meta. A missing value
// is either one the requester was asked for and hasn't filled in yet, or one it marked as unknown.
function cellHtml(v, m, meta, asked) {
  if (v == null && meta?.unknown) return `<span class="unknown" title="${esc(["Couldn't be found", meta.note].filter(Boolean).join(": "))}">?</span>`;
  if (v == null && asked) return `<span class="awaiting" title="Asked ${esc(S.d.source || "the requester")}, waiting for it"><i></i><i></i><i></i><span class="sr-only">waiting</span></span>`;
  const html = valueHtml(v, m);
  if (!meta || v == null) return html;
  const tip = [meta.estimate ? "Estimate" : "", meta.source ? "Source: " + meta.source : "", meta.note || ""].filter(Boolean).join(" · ");
  return `<span class="${meta.estimate ? "estimate" : "sourced"}" title="${esc(tip)}">${meta.estimate ? "≈ " : ""}${html}</span>`;
}

// Returns HTML; every branch escapes its own output.
function valueHtml(v, m) {
  if (v === null || v === undefined) return "—";
  if (typeof v === "boolean") return v ? `<span class="bool yes">${icon("check", 13)}Yes</span>` : `<span class="bool no">${icon("x", 13)}No</span>`;
  if (Array.isArray(v)) return esc(v.map(String).join(", "));
  if (typeof v === "object") return esc(JSON.stringify(v));
  // "1 day", not "1 days", for the common time units.
  const unit = m.unit ? " " + esc(Math.abs(v) === 1 && /^(second|minute|hour|day|week|month|year)s$/i.test(m.unit) ? m.unit.slice(0, -1) : m.unit) : "";
  if (typeof v === "number") {
    const n = v.toLocaleString(undefined, { maximumFractionDigits: 4 });
    return /^[$€£¥]$/.test(m.unit) ? esc(m.unit) + n : n + unit;  // "$41", "41 SEK"
  }
  if (/^https?:\/\//.test(v)) return `<a href="${esc(v)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${esc(v.replace(/^https?:\/\/(www\.)?/, "").slice(0, 40))}</a>`;
  return esc(v) + unit;
}

// ------------------------------------------------------------------ data loading

async function loadList() {
  const [list, goals, feedback] = await Promise.all([api("GET", "/api/decisions?status=all&limit=500"), api("GET", "/api/goals?status=all"), api("GET", "/api/feedback")]);
  S.list = list.decisions;
  S.goals = goals.goals;
  S.feedback = feedback.feedback;
  S.feedbackAsks = feedback.asks;
  renderSidebar();
}

// Spaces only show up in the GUI once there's more than one to tell apart.
const multiSpace = () => (S.config?.spaces || []).length > 1;
const inSpace = (d) => !S.space || d.space === S.space;
// Each space has a color (one of SPACE_COLORS; app.css has its shades under [data-accent]).
const spaceColor = (name) => (S.config?.spaces || []).find((s) => s.name === name)?.color || "indigo";
// The default deadline where a decision is: its space's own, or the server's.
const deadlineDays = (d) => (S.config?.spaces || []).find((s) => s.name === d.space)?.deadline_days ?? S.config?.deadline_days;
const spaceDot = (name) => `<span class="space-dot" data-accent="${esc(spaceColor(name))}"></span>`;
const spaceChip = (d) => multiSpace() ? `<span class="chip space" title="Space">${spaceDot(d.space)}${esc(d.space)}</span>` : "";

// The page wears the color of the space in view: the one picked in the sidebar, or with all of them
// showing, the space of the decision or goal that's open.
function applyAccent() {
  const spaces = S.config?.spaces || [];
  const color = spaceColor(S.space || S.d?.space || S.goal?.space || (spaces.length === 1 ? spaces[0].name : ""));
  const root = document.documentElement;
  if (root.dataset.accent === color) return;
  root.dataset.accent = color;
  const fill = getComputedStyle(root).getPropertyValue("--accent-fill").trim();
  const fav = $("link[rel=icon]");
  if (fill) fav.href = fav.getAttribute("href").replace(/fill='%23[0-9a-f]{6}'/i, `fill='%23${fill.slice(1)}'`);
}

let loadSeq = 0;
async function loadDecision(id, { keepSelection = false } = {}) {
  const seq = ++loadSeq;
  const [d, ev, dl, ls] = await Promise.all([
    api("GET", `/api/decisions/${id}`),
    api("GET", `/api/decisions/${id}/events`),
    api("GET", `/api/deliveries?decision=${id}`),
    api("GET", `/api/decisions/${id}/listeners`),
  ]);
  let resumer;
  try { resumer = await api("GET", resumerPath(d)); } catch {}
  // A slower response for a decision you've since left must not replace the one you're looking at.
  if (seq !== loadSeq) return;
  S.listeners = ls.listeners;
  S.resumer = resumer;
  const switched = !S.d || S.d.id !== d.id;
  S.d = d;
  S.events = ev.events;
  S.deliveries = dl.deliveries;
  if (switched || !keepSelection) {
    S.selection = new Set(d.resolution ? d.resolution.selected : []);
    if (switched) { S.focus = -1; S.editing = S.addingTag = false; S.silenced = new Set(); }
  }
  for (const s of [...S.selection]) if (!d.options.some((o) => o.id === s)) S.selection.delete(s);
  renderDecision();
  renderSidebar();
  if (switched) announce(`Loaded ${d.id}: ${d.title}`);
}

// Screen-reader announcements that survive re-renders.
const announce = (text) => { const el = $("#sr-status"); if (el) { el.textContent = ""; setTimeout(() => (el.textContent = text), 50); } };

let pollAbort = 0, pollWait = null;
async function poll() {
  const me = ++pollAbort;
  S.cursor = S.config.cursor;
  let failed = 0;
  while (me === pollAbort) {
    const wait = pollWait = new AbortController();
    try {
      const r = await api("GET", `/api/events?after=${S.cursor}&wait=${S.offline ? 0 : 25}&limit=500`, undefined, wait.signal);
      failed = 0;
      if (r.events.length) {
        S.cursor = r.cursor;
        // Which spaces there are, and their colors, come with the config, and Settings lists their machines.
        const spaced = r.events.some((e) => /^(space|token)\./.test(e.type));
        if (spaced) S.config = await api("GET", "/api/config");
        await loadList();
        if (spaced && location.pathname === "/settings" && !isTyping() && !dialogOpen()) await renderSettings();
        else if (S.d && r.events.some((e) => e.decision_id === S.d.id)) {
          if (!isTyping()) await loadDecision(S.d.id, { keepSelection: true });
          else S.stale = true;
        } else if ((S.goal || location.pathname === "/map") && !isTyping() && !dialogOpen()) {
          // The goal page and the map show decisions too, so any change can matter there.
          await (S.goal ? loadGoal(S.goal.id) : renderMap());
        } else if (location.pathname === "/feedback" && !dialogOpen()) renderFeedback();
        else if (S.session && location.pathname.startsWith("/s/") && !dialogOpen()) await loadSession(S.session.session_id);
        else if (location.pathname === "/sessions" && !dialogOpen()) await renderSessions();
      }
      if (S.offline) { S.offline = false; $("#conn").hidden = true; await loadList(); if (S.d && !isTyping()) await loadDecision(S.d.id, { keepSelection: true }); }
    } catch {
      if (wait.signal.aborted) continue;  // back in view: ask again now
      // Live updates stopped: say so instead of quietly showing stale data. One failure can be a phone waking up.
      if (++failed > 1 && !document.hidden && !S.offline) { S.offline = true; $("#conn").hidden = false; }
      await new Promise((r) => setTimeout(r, failed > 1 ? 3000 : 1000));
    }
  }
}
// A phone suspends the page in the background, and the request that was waiting may never answer after that.
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return keepScroll();
  if (!pollWait) return;  // still starting
  pollWait.abort();
  renderSidebar();
  if (S.d) setHtml($("#deadline-card"), deadlineHtml(S.d));
});

// ------------------------------------------------------------------ routing

// What scrolls: the page itself on narrow screens, else the main column.
const scroller = () => narrow.matches ? document.scrollingElement : $("#main");
history.scrollRestoration = "manual";
const keepScroll = () => history.replaceState({ ...history.state, scroll: scroller().scrollTop }, "");

// A new page starts at its top, and going back to one returns to where you were in it.
async function navigate(path, replace) {
  if (replace) { history.replaceState({}, "", path); return route(); }
  keepScroll();
  history.pushState({}, "", path);
  await showAt(location.hash ? null : 0);
}
async function showAt(top) {
  const at = location.href;
  await route();
  if (top !== null && location.href === at) scroller().scrollTop = top;
}

function renderSkeleton() {
  $("#main").innerHTML = `<div class="page" aria-busy="true" aria-label="Loading"><div class="skel skel-line" style="width:120px"></div>
    <div class="skel skel-title"></div><div class="skel skel-line" style="width:40%"></div><div class="skel skel-line" style="width:70%;margin-top:24px"></div>
    <div class="skel skel-line" style="width:62%"></div><div class="skel skel-block"></div></div>`;
}
function renderError(e, retry = "retry") {
  $("#main").innerHTML = `<div class="page"><div class="empty-state error-state" role="alert"><span class="es-ic">${icon("wifi", 24)}</span>
    <h2>${/fetch|network/i.test(e.message) ? "Can't reach the decisions server" : "Something went wrong"}</h2>
    <p>${esc(e.message)}. Check that the server is running, then try again.</p>
    <button class="btn primary" data-action="${retry}">${icon("rotate", 15)}Retry</button></div></div>`;
}

async function route() {
  const path = location.pathname;
  drawer(false);
  const m = path.match(/^\/d\/([^/]+)/);
  const gm = path.match(/^\/g\/([^/]+)/);
  if ((m && S.d?.id !== decodeURIComponent(m[1])) || (gm && S.goal?.id !== decodeURIComponent(gm[1]))) renderSkeleton();
  try {
    if (m) { S.goal = null; return await loadDecision(decodeURIComponent(m[1])); }
    S.d = null;
    if (gm) return await loadGoal(decodeURIComponent(gm[1]));
    S.goal = null;
    const sm = path.match(/^\/s\/([^/]+)/);
    if (!sm) S.session = null;
    else if (S.session?.session_id !== decodeURIComponent(sm[1])) renderSkeleton();
    renderSidebar();
    if (path === "/map") return await renderMap();
    if (path === "/settings") return await renderSettings();
    if (path === "/feedback") { S.feedbackTarget = null; return renderFeedback(); }  // show what the link names, again
    if (path === "/sessions") return await renderSessions();
    if (sm) return await loadSession(decodeURIComponent(sm[1]));
    const first = S.list.filter((d) => actionable(d) && inSpace(d)).sort(byImportance)[0];
    if (first) return navigate(`/d/${first.id}`, true);
    const proof = S.goals.filter((g) => proofWaiting(g) && inSpace(g)).sort(byProofSince)[0];
    if (proof) return navigate(`/g/${proof.id}`, true);
    const more = S.list.find((d) => asksMore(d) && inSpace(d));
    if (more) return navigate(`/d/${more.id}`, true);
    renderEmpty();
  } catch (e) {
    // Let go of the page you were on: its title, keys and live updates must not act behind the error.
    S.d = S.goal = null;
    renderSidebar();
    renderError(e);
  }
}

// ------------------------------------------------------------------ sidebar

// Replace an element's HTML only when it changed, so periodic refreshes keep focus, hover and scroll.
function setHtml(el, html) {
  if (!el || el.__html === html) return;
  withFocus(() => { el.innerHTML = html; el.__html = html; });
}

const STATUS_NAMES = { open: "Open", resolved: "Resolved", expired: "Expired", cancelled: "Cancelled", all: "All" };

function renderSidebar() {
  const spaces = (S.config?.spaces || []).map((s) => s.name);
  if (S.space && !spaces.includes(S.space)) S.space = "";
  applyAccent();
  if (!STATUS_NAMES[S.status]) S.status = "open";
  const spaceTabs = $("#space-tabs");
  spaceTabs.hidden = !multiSpace();
  if (multiSpace()) {
    const openIn = (s) => [...S.list.filter((d) => actionable(d) || asksMore(d)), ...S.goals.filter(proofWaiting)].filter((x) => !s || x.space === s).length;
    setHtml(spaceTabs, ["", ...spaces].map((s) => { const n = openIn(s);
      return `<button class="tab ${S.space === s ? "active" : ""} ${n ? "has-open" : ""}" data-space="${esc(s)}" ${s ? `data-accent="${esc(spaceColor(s))}"` : ""} aria-pressed="${S.space === s}">${s ? spaceDot(s) + esc(s) : "All spaces"}<span class="n">${n || ""}</span></button>`; }).join(""));
  }
  const list = S.list.filter(inSpace);
  S.counts = { open: 0, resolved: 0, expired: 0, cancelled: 0, all: list.length };
  for (const d of list) S.counts[d.status]++;
  // The badge counts what you can act on: decisions, and proofs to agree on or run. Decisions waiting on another one come later.
  const open = list.filter(actionable).sort(byImportance);
  const proofs = S.goals.filter((g) => inSpace(g) && proofWaiting(g)).sort(byProofSince);
  const more = list.filter(asksMore);
  const waiting = open.length + proofs.length + more.length;
  const later = list.filter(isWaiting).length;
  setHtml($("#status-tabs"), Object.keys(STATUS_NAMES).map((t) =>
    `<button class="tab ${S.status === t ? "active" : ""} ${t === "open" && waiting ? "has-open" : ""}" data-status="${t}" aria-pressed="${S.status === t}" title="${S.counts[t]} ${STATUS_NAMES[t].toLowerCase()}${t === "open" && later ? `, ${later} waiting on another decision` : ""}${t === "open" && proofs.length ? `, ${proofs.length} goal${proofs.length === 1 ? "" : "s"} with something to agree on, run, judge or allow` : ""}">${STATUS_NAMES[t]}${t === "open" && waiting ? `<span class="n">${waiting}</span>` : ""}</button>`).join(""));
  $("#settings-btn").classList.toggle("active", location.pathname === "/settings");
  $("#map-btn").classList.toggle("active", location.pathname === "/map" || !!S.goal);
  const openFeedback = S.feedback.filter((f) => inSpace(f) && f.status === "open").length;
  for (const btn of [$("#feedback-btn"), $("#mb-feedback")]) {
    btn.classList.toggle("has-new", openFeedback > 0);
    btn.title = `Feedback from agents on Decisions${openFeedback ? `: ${openFeedback} open` : ""}`;
  }
  $("#feedback-btn").classList.toggle("active", location.pathname === "/feedback");
  $("#sessions-btn").classList.toggle("active", location.pathname === "/sessions" || location.pathname.startsWith("/s/"));
  // The tab's title and the phone's top bar are set here only, so no page's name outlives the page.
  const session = location.pathname.startsWith("/s/") && S.session ? `${S.session.session.agent || "Agent"} session` : "";
  const page = { "/map": "Map", "/feedback": "Feedback", "/sessions": "Sessions", "/settings": "Settings" }[location.pathname];
  document.title = (waiting ? `(${waiting}) ` : "") + (S.d ? `${S.d.id} · ${S.d.title}` : S.goal ? `${S.goal.id} · ${S.goal.title}`
    : session || page || "Decisions");
  setHtml($("#mb-title"), `<span class="mb-name">${esc(session || "Decisions")}</span>${waiting ? `<span class="n" aria-label="${waiting} waiting on you">${waiting}</span>` : ""}`);
  setHtml($("#attention"), open.length
    ? `<a href="/d/${open[0].id}" data-nav class="attention ${isHigh(open[0]) ? "urgent" : urgency(open[0])}" title="${isHigh(open[0]) ? "High priority comes first" : "Undecided decisions expire at their deadline"}">
        <span class="att-ic">${icon(isHigh(open[0]) ? "flag" : urgency(open[0]) ? "clock" : "inbox", 15)}</span>
        <div><strong>${waiting} waiting on you</strong>
        <span>${isHigh(open[0]) ? `High priority · ${esc(open[0].id)}` : open[0].due_at ? `${until(open[0].due_at) === "now" ? "Expiring now" : `Next expires in ${until(open[0].due_at)}`} · ${esc(open[0].id)}` : `Oldest: ${esc(open[0].id)}`}</span></div></a>`
    : proofs.length
    ? `<a href="/g/${proofs[0].id}" data-nav class="attention" title="${PROOF_ATTENTION[proofWaiting(proofs[0])][1]}">
        <span class="att-ic">${icon(proofWaiting(proofs[0]) === "permissions" ? "key" : "shield", 15)}</span>
        <div><strong>${waiting} waiting on you</strong>
        <span>${PROOF_ATTENTION[proofWaiting(proofs[0])][0]} · ${esc(proofs[0].id)}</span></div></a>`
    : more.length
    ? `<a href="/d/${esc(more[0].id)}" data-nav class="attention" title="${PROOF_ATTENTION.permissions[1]}">
        <span class="att-ic">${icon("key", 15)}</span>
        <div><strong>${waiting} waiting on you</strong>
        <span>${PROOF_ATTENTION.permissions[0]} · ${esc(more[0].id)}</span></div></a>`
    : `<div class="attention clear"><span class="att-ic">${icon("check", 15)}</span><div><strong>All caught up</strong><span>${later ? `${later} more once others are decided` : "Nothing is waiting on you"}</span></div></div>`);
  const tagsOf = decisionTags();
  const goalTagged = S.goals.some((g) => inSpace(g) && g.tags.length);
  const known = [...new Set([...S.listTags, ...S.listNotTags, ...list.flatMap(tagsOf)])].sort();
  const listTags = $("#list-tags");
  listTags.hidden = !known.length && !goalTagged;
  setHtml(listTags, `${known.map((t) => {
    const only = S.listTags.includes(t), not = S.listNotTags.includes(t);
    return `<button class="tagb ${only ? "on" : not ? "not" : ""}" data-action="list-tag" data-tag="${esc(t)}" aria-pressed="${only || not}" aria-label="${not ? "Not " : ""}#${esc(t)}"
      title="${only ? "Showing only these. Click to hide them instead" : not ? "Hidden. Click to stop filtering on this tag" : "Click to show only these, twice to hide them"}">#${esc(t)}</button>`;
  }).join("")}
    ${S.listTags.length || S.listNotTags.length ? `<button class="btn small ghost" data-action="list-tags-clear">Show all</button>` : ""}
    ${goalTagged ? `<label class="inherit" title="A decision also has the tags of the goals it's a step toward, like on the map"><input type="checkbox" data-action="list-inherit" ${S.listInherit ? "checked" : ""}>Goals' tags too</label>` : ""}`);
  const q = S.q.toLowerCase();
  let items = list.filter((d) => (S.status === "all" || d.status === S.status || (S.status === "open" && asksMore(d))) &&
    passesTags(tagsOf(d), S.listTags, S.listNotTags) &&
    (!q || d.title.toLowerCase().includes(q) || d.id.toLowerCase().includes(q) || (d.source || "").toLowerCase().includes(q)));
  // What matters most first: open decisions by priority, then deadline, then those waiting on another one, then everything else.
  items = [...items.filter(actionable).sort(byImportance), ...(S.status === "open" ? items.filter(asksMore) : []), ...items.filter(isWaiting),
    ...items.filter((d) => d.status !== "open" && !(S.status === "open" && asksMore(d)))];
  const sep = `<span class="sep" aria-hidden="true">·</span>`;
  // Proofs to agree on or run are open too. They're on goals, so they filter by the goal's tags.
  const proofItems = ["open", "all"].includes(S.status) ? proofs.filter((g) =>
    passesTags(g.tags, S.listTags, S.listNotTags) &&
    (!q || g.title.toLowerCase().includes(q) || g.id.toLowerCase().includes(q))) : [];
  const proofRows = proofItems.map((g) => {
    const current = S.goal?.id === g.id;
    return `<a href="/g/${esc(g.id)}" data-nav class="dl-item proof ${current ? "active" : ""}" ${current ? `aria-current="page"` : ""}>
      <span class="si proof" title="${proofWaiting(g) === "permissions" ? "Asks to be allowed more" : "A goal's proof"}">${icon(proofWaiting(g) === "permissions" ? "key" : "shield", 14)}</span><span class="dl-title">${esc(g.title)}</span>
      <div class="dl-meta"><span class="dl-id">${esc(g.id)}</span>
        ${multiSpace() && !S.space ? `${sep}<span class="dl-space">${spaceDot(g.space)}${esc(g.space)}</span>` : ""}
        ${sep}<span class="dl-source">${PROOF_WAITING[proofWaiting(g)]}</span>
        <span class="dl-due" title="${{ agree: "Proposed", judge: "Waiting for your verdict since", pause: "Asked for", permissions: "Asked for" }[proofWaiting(g)] || "Flagged ready"} ${esc(fullTime(proofSince(g)))}">${ago(proofSince(g))}</span>
      </div></a>`;
  }).join("");
  setHtml($("#decision-list"), items.length || proofItems.length ? proofRows + items.map((d) => {
    const pending = Object.keys(d.pending_attribute_requests || {}).length;
    const due = actionable(d) && d.due_at;
    const live = d.option_count - d.excluded_count;
    const meta = [
      `<span class="dl-id" title="${d.excluded_count ? `${live} of ` : ""}${d.option_count} option${d.option_count === 1 ? "" : "s"}${d.excluded_count ? " in play" : ""}">${esc(d.id)}</span>`,
      multiSpace() && !S.space ? `<span class="dl-space">${spaceDot(d.space)}${esc(d.space)}</span>` : "",
      d.source ? `<span class="dl-source">${esc(d.source)}</span>` : "",
    ].filter(Boolean).join(sep);
    const current = S.d && S.d.id === d.id;
    return `<a href="/d/${esc(d.id)}" data-nav class="dl-item ${current ? "active" : ""} ${d.status} ${urgency(d)} ${isWaiting(d) ? "waiting" : ""}" ${current ? `aria-current="page"` : ""}>
      ${statusIcon(d)}<span class="dl-title">${esc(d.title)}</span>
      <div class="dl-meta">${meta}
        ${isHigh(d) && d.status === "open" ? `<span class="dl-flag bad" title="High priority: it matters whether you answer this">${icon("flag", 12)}high</span>` : ""}
        ${d.permission_asks?.length ? `<span class="dl-flag warn" title="Its session asks for more than you agreed to">${icon("key", 12)}asks</span>` : ""}
        ${pending ? `<span class="dl-flag" title="Waiting for values asked of the requester"><span class="dot"></span>attrs</span>` : ""}
        ${["pending", "failed"].includes(d.resume_state?.status) && (d.status === "resolved" || d.resume_state.trigger === "decision.cancelled") ? `<span class="dl-flag bad" title="The requesting agent hasn't been resumed"><span class="dot bad"></span>not resumed</span>` : ""}
        ${d.resume_state?.status === "waiting" && !d.resume_state.detail?.told ? `<span class="dl-flag warn" title="${esc(d.resume_state.detail?.reason || "")}"><span class="dot"></span>resume waits</span>` : ""}
        ${d.outdated_by?.length && d.status === "resolved" ? `<span class="dl-flag" title="${esc(d.outdated_by.join(", "))} changed after this was decided"><span class="dot"></span>outdated</span>` : ""}
        ${isWaiting(d) ? `<span class="dl-due" title="Can't be decided until ${esc(d.waiting_on.join(", "))} is">after ${esc(d.waiting_on[0])}</span>`
          : due ? `<span class="dl-due" title="Expires ${esc(fullTime(d.due_at))} unless decided${d.due_reason ? `: ${esc(d.due_reason)}` : ""}">${until(d.due_at)}</span>`
              : `<span class="dl-due" title="${esc(fullTime(d.created_at))}">${d.status === "expired" ? "expired" : ago(d.updated_at || d.created_at)}</span>`}
      </div></a>`;
  }).join("") : `<div class="list-empty">${q ? `No decisions match “${esc(S.q)}”.` : `No ${S.status === "all" ? "" : esc(STATUS_NAMES[S.status].toLowerCase()) + " "}decisions${[["with", S.listTags], ["without", S.listNotTags]].map(([word, tags]) =>
    tags.length ? ` ${word} ${tags.map((t) => `#${esc(t)}`).join(" or ")}` : "").join("")}.`}</div>`);
}

// A decision's tags for the sidebar filter: its own, plus its goals' while listInherit is on.
function decisionTags() {
  const goalTags = new Map(S.listInherit ? S.goals.map((g) => [g.id, g.tags]) : []);
  return (d) => [...new Set([...d.tags, ...d.goals.flatMap((g) => goalTags.get(g) || [])])];
}

// Any of the tags to show (when there are some), and none of those to hide.
function passesTags(tags, only, not) {
  return (!only.length || tags.some((t) => only.includes(t))) && !tags.some((t) => not.includes(t));
}

// Clicking a tag goes from no filter to only it, to everything but it, and back.
function cycleTag(tag, only, not) {
  const rest = (tags) => tags.filter((t) => t !== tag);
  if (only.includes(tag)) return [rest(only), [...not, tag]];
  if (not.includes(tag)) return [only, rest(not)];
  return [[...only, tag], not];
}

function setListTags(only, not) {
  S.listTags = only;
  S.listNotTags = not;
  storage("listTags", only.length ? only.join(",") : null);
  storage("listNotTags", not.length ? not.join(",") : null);
  renderSidebar();
}

// The sidebar is a drawer on narrow screens: while closed it's inert; while open, the page behind it is.
const narrow = matchMedia("(max-width: 860px), (max-height: 500px) and (pointer: coarse)");  // as in app.css
function drawer(open = !document.body.classList.contains("drawer-open")) {
  const was = document.body.classList.contains("drawer-open");
  document.body.classList.toggle("drawer-open", open);
  $("#drawer-btn")?.setAttribute("aria-expanded", open);
  syncInert();
  // Not the search on a touch screen: its keyboard would cover the list.
  if (open && !was) ($(".dl-item.active") || $(matchMedia("(pointer: coarse)").matches ? "#sidebar .logo" : "#search"))?.focus();
  if (!open && was) $("#drawer-btn")?.focus({ preventScroll: true });
}
function syncInert() {
  const open = document.body.classList.contains("drawer-open");
  $("#sidebar").inert = narrow.matches && !open;
  $("#main").inert = $(".mobile-bar").inert = narrow.matches && open;
}
narrow.addEventListener("change", () => { if (!narrow.matches) document.body.classList.remove("drawer-open"); syncInert(); });

// ------------------------------------------------------------------ empty / settings

function renderEmpty() {
  const base = S.config?.base_url || location.origin;
  $("#main").innerHTML = `<div class="page"><div class="empty-state">
    <span class="es-ic">${icon("check", 24)}</span>
    <h2>All caught up</h2>
    <p>Nothing is waiting on you. Agents and apps ask for decisions through the API, the <code>decide</code> CLI or the agent skill, for example:</p>
<pre>curl -X POST ${esc(base)}/api/decisions \\
  -H 'Content-Type: application/json' -H 'X-Actor: my-agent' \\
  -d '{
    "title": "Which database for the new service?",
    "context": "Low write volume, needs JSON queries.",
    "attributes": {"cost": {"type": "number", "unit": "$/mo", "better": "lower"}},
    "options": [
      {"label": "Postgres", "attributes": {"cost": 25, "managed": true}},
      {"label": "SQLite",   "attributes": {"cost": 0,  "managed": false}}
    ],
    "webhooks": [{"url": "http://localhost:8790/"}]
  }'</pre></div></div>`;
}

// ------------------------------------------------------------------ feedback

const FEEDBACK_KINDS = { bug: "Bug", improvement: "Improvement", feature: "Feature request" };
const FEEDBACK_STATUS = { open: "Open", reported: "Reported", done: "Done", dismissed: "Dismissed", all: "All" };

// The issue "Report upstream" opens for the app's developers: what the agent wrote, as you edited it, and
// which version it's about. Nothing about the session, the machine or the space goes along. Its unique id does:
// the commit that addresses it lists that in decisions/fixed.txt, and this server then marks the feedback done.
function upstreamIssueUrl(f, { title, body }) {
  const about = `\n\n---\n${FEEDBACK_KINDS[f.kind] || f.kind} from an agent (${f.session?.agent || f.actor}) using Decisions ${S.config.version}, build ${S.config.build}.\nFeedback id: \`${f.uid}\`. List it in \`decisions/fixed.txt\` in the commit that addresses this, and the reporter's server closes it when it runs that code.`;
  const q = new URLSearchParams({ title, body: body.slice(0, 6000) + about, labels: f.kind === "bug" ? "bug" : "enhancement" });
  return `${S.config.feedback_issues_url}?${q}`;
}

// What agents had to say about Decisions itself, and which sessions were asked.
function renderFeedback() {
  renderSidebar();
  const all = S.feedback.filter(inSpace);
  const shown = all.filter((f) => S.feedbackStatus === "all" || f.status === S.feedbackStatus);
  const count = (st) => st === "all" ? all.length : all.filter((f) => f.status === st).length;
  const asks = S.feedbackAsks.filter(inSpace);
  const from = (f) => f.session ? `${sessionLink(f.session)} on ${esc(f.session.machine)}` : esc(f.actor);
  const main = $("#main");
  const scroll = main.querySelector(".feedback-page") ? main.scrollTop : 0;
  main.innerHTML = `<div class="page narrow feedback-page">
    <div class="map-head"><div><h1 class="d-title">Feedback</h1>
      <p>Bugs, improvements and feature requests for Decisions itself, sent by the agents that use it with <code>decide feedback send</code>. On machines that are opted in under <a href="/settings" data-nav>Settings → Machines</a>, a session in which <code>decide</code> commands failed is asked about them once everything it waited on has happened.${S.config.feedback_issues_url ? " Report upstream what the app's developers should hear about." : ""}</p></div></div>
    <div class="tag-filter" role="group" aria-label="Status">${Object.entries(FEEDBACK_STATUS).map(([st, label]) =>
      `<button class="tagb ${S.feedbackStatus === st ? "on" : ""}" data-action="feedback-filter" data-status="${st}" aria-pressed="${S.feedbackStatus === st}">${label} ${count(st)}</button>`).join("")}</div>
    <div class="fb-list">${shown.map((f) => `<article class="panel fb ${esc(f.status)}" id="${esc(f.id)}">
      <header><span class="badge fb-kind ${esc(f.kind)}">${esc(FEEDBACK_KINDS[f.kind] || f.kind)}</span><h2><span class="fb-id">${esc(f.id)}</span> ${esc(f.title)}</h2></header>
      <div class="fb-meta">${from(f)} · <span title="${esc(fullTime(f.created_at))}">${ago(f.created_at)}</span> · <code title="Its id on every server. Code that addresses it lists this in decisions/fixed.txt, and a server that runs that code marks it done.">${esc(f.uid)}</code>${multiSpace() && !S.space ? ` · ${spaceDot(f.space)}${esc(f.space)}` : ""}</div>
      ${f.body ? `<div class="context">${md(f.body)}</div>` : ""}
      ${f.status !== "open" ? `<div class="fb-outcome"><span class="badge ${f.status === "done" ? "ok" : f.status === "reported" ? "pending" : ""}">${esc(FEEDBACK_STATUS[f.status])}</span> <span title="${esc(fullTime(f.updated_at))}">${ago(f.updated_at)}</span>${f.status_note ? `<div class="context">${md(f.status_note)}</div>` : ""}</div>` : ""}
      <div class="fb-actions">${f.status === "open"
        ? `<button class="btn small" data-action="feedback-status" data-id="${esc(f.id)}" data-status="done">${icon("check", 14)}Done</button>${S.config.feedback_issues_url ? `<button class="btn small" data-action="feedback-report" data-id="${esc(f.id)}" title="Open an issue for the app's developers, with this filled in for you to edit">${icon("external", 14)}Report upstream…</button>` : ""}<button class="btn small ghost" data-action="feedback-status" data-id="${esc(f.id)}" data-status="dismissed">Dismiss</button>`
        : `${f.status === "reported" ? `<button class="btn small" data-action="feedback-status" data-id="${esc(f.id)}" data-status="done">${icon("check", 14)}Done</button>` : ""}<button class="btn small ghost" data-action="feedback-status" data-id="${esc(f.id)}" data-status="open">${icon("undo", 14)}Open again</button>`}</div>
    </article>`).join("") || `<div class="empty-state"><span class="es-ic">${icon("message", 24)}</span><h2>${all.length ? `No ${esc(FEEDBACK_STATUS[S.feedbackStatus].toLowerCase())} feedback` : "No feedback yet"}</h2>
      <p>${all.length ? "Nothing here with this status." : "Agents send it when something about Decisions got in their way. Opt a machine in under Settings → Machines to have its sessions asked."}</p></div>`}</div>
    ${asks.length ? `<section class="fb-asks"><h2>Sessions asked</h2>
      <div class="panel"><div class="table-scroll stack"><table class="plain"><tr><th>Session</th><th>Waited on</th><th>Failed commands</th><th>Asked</th><th>Sent</th></tr>
      ${asks.map((a) => { const sent = S.feedback.filter((f) => f.session?.session_id === a.session_id);
        return `<tr><td>${sessionLink(a, `${esc(a.agent)} on ${esc(a.machine)}`)}<div class="muted small mono">${esc(a.session_id)}</div></td>
          <td data-th="Waited on">${a.about.map((id) => refChip(id)).join(" ")}</td>
          <td data-th="Failed">${a.bumps.length ? `<details class="fb-bumps"><summary>${a.bumps.length} failed</summary>${a.bumps.map((b) => `<div class="fb-bump"><code>${esc(b.command)}</code><div class="muted small">${esc(b.error)}</div></div>`).join("")}</details>` : `<span class="muted">—</span>`}</td>
          <td data-th="Asked" class="nowrap"><span title="${esc(fullTime(a.asked_at))}">${ago(a.asked_at)}</span>${a.status === "failed" ? ` <span class="badge failed">Failed</span>` : a.status === "started" ? ` <span class="badge pending">Asking…</span>` : ""}</td>
          <td data-th="Sent">${sent.map((f) => `<a class="chip ref" href="#${esc(f.id)}" title="${esc(f.title)}">${esc(f.id)}</a>`).join(" ") || `<span class="muted">${a.status === "started" ? "" : "Nothing"}</span>`}</td></tr>`; }).join("")}</table></div></div></section>` : ""}
  </div>`;
  main.scrollTop = scroll;
  // A link to one piece of feedback (/feedback#F-3) shows it whatever its status.
  const target = location.hash.slice(1);
  if (/^F-\d+$/.test(target) && S.feedbackTarget !== target) {
    const f = all.find((x) => x.id === target);
    if (f && !shown.includes(f)) { S.feedbackStatus = f.status; return renderFeedback(); }
    S.feedbackTarget = target;
    document.getElementById(target)?.scrollIntoView({ block: "start" });
  }
}

// ------------------------------------------------------------------ sessions

// An agent session: what it left here (decisions it asked, goals whose proof it owns, waits, feedback), what it's
// doing now, and everything that happened to any of it.
const sessionPath = (sid) => `/s/${encodeURIComponent(sid)}`;
const sessionLink = (r, text) => r?.session_id ? `<a href="${sessionPath(r.session_id)}" data-nav title="Everything this session asked, and what it's doing now">${text || `${esc(r.agent || "agent")} session`}</a>` : "";
const homeDir = (p) => p.replace(/^\/(Users|home)\/[^/]+/, "~");
const SESSION_STATE = {
  working: { label: "Working", cls: "active", ic: "play" },
  to_wake: { label: "To be resumed", cls: "pending", ic: "clock" },
  failed: { label: "Resume failed", cls: "failed", ic: "ban" },
  asks_you: { label: "Waiting on you", cls: "pending", ic: "help" },
  waiting: { label: "Waiting", cls: "", ic: "clock" },
  open: { label: "Working toward a goal", cls: "active", ic: "target" },
  idle: { label: "Idle", cls: "", ic: "check-circle" },
};
// Waits have no page of their own: their chip doesn't link anywhere.
const subjectChip = (id, title) => id.startsWith("W-") ? `<span class="chip ref" title="${esc(title || "")}">${esc(id)}</span>` : refChip(id, title);
// `x`: what has that state. A session the user appointed that hasn't started is started, not resumed.
const sessionStateLabel = (state, x) => state === "to_wake" && x?.resume_state?.trigger === "steward.appointed" ? "To be started" : SESSION_STATE[state].label;
const sessionBadge = (state, x) => `<span class="badge session-state ${SESSION_STATE[state].cls}">${sessionStateLabel(state, x)}</span>`;

async function loadSession(sid) {
  const s = await api("GET", `/api/sessions/${encodeURIComponent(sid)}`);
  let resumer;
  if (s.session.machine) try { resumer = await api("GET", resumerOf(s.session.machine, s.spaces.length === 1 ? s.spaces[0] : "")); } catch {}
  if (decodeURIComponent(location.pathname.slice(3)) !== sid) return;  // you've moved on
  S.session = s;
  S.sessionResumer = resumer;
  renderSession();
}

// What one thing the session left here means for it now, in a sentence.
function sessionNowText(x, agent) {
  const st = x.resume_state || {};
  const born = st.trigger === "steward.appointed";  // a new session, that the resumer starts
  switch (x.activity) {
    case "working": return `The ${agent} session is working on it, ${born ? "started" : "resumed"} <span title="${esc(fullTime(st.since))}">${ago(st.since)}</span>.${whereText(st)}${progressHtml(st)}`;
    case "to_wake": return st.status === "waiting" ? waitingText(st, agent).text : `${born ? "To be started: you appointed it." : `To be resumed with the news (${esc(st.trigger || "")}).`}${requestedText(st)}`;
    case "failed": return st.status === "capped" ? "The proof failed too many times in a row to resume it again." : `${born ? "Starting" : "Resuming"} it failed <span title="${esc(fullTime(st.since))}">${ago(st.since)}</span>${st.detail?.error ? `: ${esc(st.detail.error)}` : ""}.`;
    case "asks_you":
      if (x.asks === "permissions") return "It asks to be allowed more.";
      if (x.kind === "decision") return `Open, for you to decide${isHigh(x) ? ", high priority" : ""}${x.due_at ? `, due in ${esc(until(x.due_at))}` : ""}.`;
      return { agree: "Its proof waits for you to agree to it.", judge: "Its result waits for your verdict.",
               rerun: "Its proof never reported back: run it again.", pause: "An agent asks you to pause it." }[x.asks];
    case "waiting": return x.waiting_on?.length ? `Locked until ${subjectLinks(x.waiting_on)} ${x.waiting_on.length > 1 ? "are" : "is"} decided.` : `Resumes once ${subjectLinks(x.subjects.filter((y) => !x.settled.includes(y)))} ${x.subjects.length - x.settled.length > 1 ? "are" : "is"} settled too (${x.settled.length} of ${x.subjects.length}).`;
    case "open": return "The agent works toward it.";
  }
  return "";
}

// What failed to wake the session, or wasn't picked up, can be run again from its row.
function sessionAgain(x) {
  const st = x.resume_state || {};
  const stale = st.status === "pending" && Date.now() - new Date(st.since).getTime() > 60000;
  return x.activity === "failed" || (x.activity === "to_wake" && stale) ? ` ${againBtn(x.id, st, false)}` : "";
}

// A wait's or feedback's event: they have no decision or goal of their own.
function sessionEventText(e) {
  const x = e.data;
  const quote = (t) => (t ? `<div class="sub">“${esc(t)}”</div>` : "");
  switch (e.type) {
    case "wait.created": return `made <strong>${esc(x.wait)}</strong>: resume the session once ${subjectLinks(x.on)} ${x.on.length > 1 ? "are" : "is"} settled`;
    case "wait.done": return `noted that everything <strong>${esc(x.wait)}</strong> waits for is settled, the last by ${subjectLinks([x.by])}`;
    case "wait.cancelled": return `called off <strong>${esc(x.wait)}</strong>${quote(x.note)}`;
    case "feedback.sent": return `sent feedback <a href="/feedback#${esc(x.feedback.id)}" data-nav>${esc(x.feedback.id)}</a>: ${esc(x.feedback.title)}`;
    case "feedback.updated": return `marked feedback <a href="/feedback#${esc(x.id)}" data-nav>${esc(x.id)}</a> ${esc(x.status[1])}${quote(x.note)}`;
    case "feedback.asked": return "asked the session for feedback on Decisions";
    case "feedback.ask_finished": return "finished asking the session for feedback";
    case "feedback.ask_failed": return `couldn't ask the session for feedback${quote(x.error)}`;
  }
  // What's left is the resumer waking a wait's session.
  return x.wait ? `<strong>${esc(x.wait)}</strong>: ${eventText(e)}` : esc(e.type);
}

function sessionEventHtml(e, s) {
  let text, ic, tone, about = e.decision_id || e.goal_id;
  if (e.decision_id) {
    const d = s.decisions.find((y) => y.id === e.decision_id);
    text = eventText(e, d && { options: Object.entries(d.options).map(([id, label]) => ({ id, label })) });
    ic = EVENT_ICONS[e.type] || "sparkle"; tone = EVENT_TONE[e.type] || "";
  } else if (e.goal_id) {
    text = goalEventText(e); ic = goalEventIcon(e); tone = goalEventTone(e);
  } else {
    text = sessionEventText(e);
    ic = { "wait.created": "clock", "wait.done": "check", "wait.cancelled": "ban", "feedback.sent": "message", "feedback.updated": "message", "feedback.asked": "help", "feedback.ask_finished": "check", "feedback.ask_failed": "ban" }[e.type] || EVENT_ICONS[e.type] || "sparkle";
    tone = e.type === "resume.failed" || e.type === "feedback.ask_failed" ? "bad" : "";
  }
  const title = about && (s.decisions.find((y) => y.id === about) || s.goals.find((y) => y.id === about))?.title;
  return `<li><span class="ic ${tone}">${icon(ic, 14)}</span>
    <div class="ev">${about ? `${refChip(about, title)} ` : ""}<span class="who">${esc(e.actor)}</span> <span class="what">${text}</span><span class="when" title="${esc(fullTime(e.ts))}">${ago(e.ts)}</span>
      <details><summary>Technical details</summary><div class="tech">#${e.seq} · ${esc(e.type)} · hash ${esc(e.hash.slice(0, 16))}…</div><pre>${esc(JSON.stringify(e.data, null, 2))}</pre></details></div></li>`;
}

function renderSession() {
  const s = S.session, r = s.session, agent = esc(r.agent || "agent");
  const st = SESSION_STATE[s.state];
  const lead = s.now[0];
  // One you appointed that hasn't started yet: there's no conversation to resume.
  const unborn = s.goals.some((g) => g.resume_state?.trigger === "steward.appointed" && g.resume_state.status !== "finished");
  const headline = lead ? `${subjectChip(lead.id, lead.title)} ${sessionNowText(lead, agent)}` : s.decisions.length + s.goals.length + s.waits.length
    ? "Everything it asked is settled, and it has heard about it." : "It has only sent feedback.";
  const rs = S.sessionResumer;
  const row = (x) => `<tr><td class="nowrap">${subjectChip(x.id, x.title)}</td><td>${esc(x.title || `Resume once ${x.subjects.join(", ")} ${x.subjects.length > 1 ? "are" : "is"} settled`)}</td>
    <td class="nowrap">${x.activity ? sessionBadge(x.activity, x) : `<span class="badge status ${esc(x.status)}">${esc(x.status)}</span>`}</td>
    <td class="muted">${x.activity ? sessionNowText(x, agent) + sessionAgain(x) : x.outcome?.length ? esc(x.outcome.join(", ")) : ""}</td></tr>`;
  const settled = [...s.decisions.map((x) => ({ ...x, kind: "decision" })), ...s.goals.map((x) => ({ ...x, kind: "goal" })),
                   ...s.waits.map((x) => ({ ...x, kind: "wait" }))]
    .filter((x) => !x.activity).sort((a, b) => (b.updated_at || b.closed_at || "").localeCompare(a.updated_at || a.closed_at || ""));
  const main = $("#main");
  const scroll = main.querySelector(".session-page") ? main.scrollTop : 0;
  main.innerHTML = `<div class="page narrow session-page">
    <nav class="crumbs" aria-label="Breadcrumb"><a href="/sessions" data-nav class="muted">Sessions</a>${icon("chevron", 14)}<span class="mono">${esc(s.session_id.slice(0, 8))}</span></nav>
    <div class="d-top"><h1 class="d-title">${agent} session${r.machine ? ` on ${esc(r.machine)}` : ""}</h1>${sessionBadge(s.state, lead)}</div>
    <div class="status-row">
      <span class="item"><code title="Session id">${esc(s.session_id)}</code></span>
      ${r.cwd ? `<span class="item muted">${icon("terminal", 14)}<code>${esc(homeDir(r.cwd))}</code></span>` : ""}
      ${multiSpace() ? s.spaces.map((x) => `<span class="item">${spaceDot(x)}${esc(x)}</span>`).join("") : ""}
      <span class="item muted" title="${esc(fullTime(s.first_at))}">first seen ${ago(s.first_at)}</span>
      <span class="item muted" title="${esc(fullTime(s.last_at))}">last activity ${ago(s.last_at)}</span>
    </div>
    <div class="callout ${s.state === "failed" ? "bad" : s.state === "idle" ? "ok" : ["to_wake", "asks_you"].includes(s.state) ? "warn" : ""}">${icon(st.ic, 18)}
      <div class="callout-main"><div><strong class="c-title">${sessionStateLabel(s.state, lead)}</strong> <span class="muted">· ${headline}</span></div>
        <div class="small">${rs ? `Resumer on ${esc(r.machine)}: ${resumerState(rs, "")}` : ""} · permissions: ${runLeashHtml(r, lead?.resume_state)}</div></div>
      ${s.state === "working" || unborn ? "" : `<div class="callout-actions"><button class="btn small" data-action="copy-session-resume">${icon("terminal", 14)}${r.resume_command ? "Copy resume command" : "Copy session ID"}</button></div>`}</div>
    <div class="session-stats">
      <div><span>Decisions</span><strong>${s.decisions.length}</strong></div>
      <div><span>Goals</span><strong>${s.goals.length}</strong></div>
      <div><span>Waits</span><strong>${s.waits.length}</strong></div>
      <div><span>Times resumed</span><strong>${s.resumes}</strong></div>
    </div>
    <section class="block"><div class="block-head"><h2>Now</h2><span class="count">${s.now.length ? `${s.now.length} going on` : "nothing going on"}</span></div>
      ${s.now.length ? `<div class="panel"><div class="table-scroll stack"><table class="plain session-now">${s.now.map(row).join("")}</table></div></div>`
        : `<p class="section-note">Nothing it asked is open, and it isn't being resumed.</p>`}</section>
    ${settled.length ? `<section class="block"><details class="session-settled"><summary class="block-head"><h2>Settled</h2><span class="count">${settled.length}</span></summary>
      <div class="panel"><div class="table-scroll stack"><table class="plain">${settled.map(row).join("")}</table></div></div></details></section>` : ""}
    ${s.feedback.length || s.feedback_ask ? `<section class="block"><div class="block-head"><h2>Feedback</h2></div>
      ${s.feedback.map((f) => `<div><a href="/feedback#${esc(f.id)}" data-nav class="chip ref">${esc(f.id)}</a> ${esc(f.title)} <span class="badge">${esc(f.status)}</span></div>`).join("")}
      ${s.feedback_ask ? `<p class="section-note">Asked for feedback <span title="${esc(fullTime(s.feedback_ask.asked_at))}">${ago(s.feedback_ask.asked_at)}</span> (${esc(s.feedback_ask.status)}).</p>` : ""}</section>` : ""}
    <section class="block"><div class="block-head"><h2>History</h2><span class="count" title="Every event about what this session asked, newest first">${s.events} event${s.events === 1 ? "" : "s"}${s.history.length < s.events ? `, the latest ${s.history.length} shown` : ""}</span></div>
      <ul class="timeline">${s.history.map((e) => sessionEventHtml(e, s)).join("")}</ul></section>
  </div>`;
  main.scrollTop = scroll;
  renderSidebar();
}

async function renderSessions() {
  const [{ sessions }, { subjects }] = await Promise.all([api("GET", "/api/sessions"), api("GET", "/api/listeners")]);
  const list = sessions.filter((x) => !S.space || x.spaces.includes(S.space));
  const heard = subjects.filter((x) => !S.space || x.space === S.space);
  if (location.pathname !== "/sessions") return;
  S.sessions = list;
  const main = $("#main");
  main.innerHTML = `<div class="page narrow sessions-page">
    <div class="map-head"><div><h1 class="d-title">Sessions</h1>
      <p>The agent sessions that asked you something here, the ones with something going on first. Open one for what it's doing now and everything that happened to what it asked.</p></div></div>
    ${list.length ? `<div class="panel"><div class="table-scroll stack"><table class="plain sessions-table">
      <tr><th>Session</th><th>State</th><th>Now</th><th>Resumed</th><th>Last activity</th></tr>
      ${list.map((x) => `<tr data-href="${sessionPath(x.session_id)}">
        <td><a href="${sessionPath(x.session_id)}" data-nav>${esc(x.session.agent || "agent")} on ${esc(x.session.machine || "?")}</a>
          <div class="muted small mono">${esc(x.session_id.slice(0, 8))}${x.session.cwd ? ` · ${esc(homeDir(x.session.cwd))}` : ""}</div></td>
        <td data-th="State" class="nowrap">${sessionBadge(x.state, x.now[0])}</td>
        <td data-th="Now">${x.now.map((y) => subjectChip(y.id, y.title)).join(" ") || `<span class="muted">—</span>`}</td>
        <td data-th="Resumed" class="muted">${x.resumes}×</td>
        <td data-th="Last activity" class="nowrap muted" title="${esc(fullTime(x.last_at))}">${ago(x.last_at)}</td></tr>`).join("")}
    </table></div></div>` : `<div class="empty-state"><span class="es-ic">${icon("terminal", 24)}</span><h2>No agent sessions yet</h2>
      <p>A session shows up here once it asks a decision, proposes a proof, waits with <code>decide after</code> or sends feedback.</p></div>`}
    ${heard.length ? `<section class="block" id="heard"><div class="block-head"><h2>Who hears what</h2><span class="count">active goals and open decisions</span></div>
      <div class="panel"><div class="table-scroll stack"><table class="plain heard-table">
      <tr><th>Goal or decision</th><th>Listeners, and what each hears</th></tr>
      ${heard.map((x) => `<tr><td><a href="/${x.id[0] === "G" ? "g" : "d"}/${esc(x.id)}" data-nav><span class="dep-id">${esc(x.id)}</span> ${esc(x.title)}</a></td>
        <td>${x.listeners.map((l) => listenerHtml(l, x.id)).join("") || `<span class="muted">Nobody is listening</span>`}</td></tr>`).join("")}</table></div></div>
      <p class="section-note">Webhooks that hear every goal and decision are in <a href="/settings" data-nav>Settings</a>.</p></section>` : ""}
  </div>`;
}

// Event types a global webhook can subscribe to, grouped and described: all those about a decision or a goal.
// Events about a wait, feedback, space or token aren't offered: their delivery wouldn't say which one.
const HOOK_EVENTS = {
  "Outcome": { "decision.resolved": "Decided", "decision.expired": "Expired undecided", "decision.cancelled": "Cancelled", "decision.reopened": "Reopened" },
  "Activity": { "decision.created": "Created", "decision.updated": "Edited or deadline moved", "decision.reminded": "Still undecided: high priority reminder", "decision.told": "Commented for the agent", "decision.commented": "Comment only, nobody told", "attributes.requested": "Attributes requested", "attributes.request_cancelled": "Attribute request withdrawn" },
  "Options": { "options.added": "Options added", "options.suggested": "Options suggested", "options.updated": "Options updated", "options.excluded": "Options ruled out", "options.included": "Options restored", "option.removed": "Option removed" },
  "Dependencies": { "decision.unblocked": "Unlocked: what it waited on is settled", "dependency.changed": "Something it depends on changed", "dependency.edited": "Something it depends on was edited while open" },
  "Goals": { "goal.created": "Goal created", "goal.updated": "Goal edited", "goal.achieved": "Goal achieved", "goal.abandoned": "Goal abandoned", "goal.reactivated": "Goal active again", "goal.retired": "Standard retired", "goal.told": "Commented for the agent", "goal.commented": "Comment only, nobody told", "steward.appointed": "Steward appointed", "steward.set": "A session took the goal on", "steward.updated": "Steward's session updated", "steward.removed": "Steward removed" },
  "Proof": { "proof.proposed": "Proof proposed", "proof.changed": "Proof changed", "proof.retargeted": "Where it runs or what it starts changed", "proof.removed": "Proof removed", "proof.agreed": "Proof agreed on", "proof.ready": "Flagged as achieved", "proof.not_ready": "Flag taken back", "proof.started": "Proof started running", "proof.requested": "Proof asked for", "proof.ran": "Result waiting for a verdict", "proof.passed": "Proof passed", "proof.failed": "Proof failed" },
  "Standards": { "standard.breached": "Breached", "standard.notice": "Notice", "standard.holding": "Holding", "standard.unchecked": "Unchecked", "standard.started": "Session started for it", "standard.start_failed": "Session couldn't start", "standard.start_waits": "Session waiting for its hours", "standard.session_ended": "Session ended", "standard.pause_asked": "Pause asked for", "standard.paused": "Paused", "standard.pause_declined": "Pause declined", "standard.unpaused": "Pause ended" },
  "Permissions": { "permissions.asked": "A session asks for more", "permissions.allowed": "More allowed", "permissions.declined": "More declined", "permissions.lapsed": "Asked for, and no longer open" },
  "Agent sessions": { "resume.requested": "Resume asked for", "resume.started": "Resume started", "resume.queued": "Queued in the open session", "resume.waiting": "Resume held off", "resume.skipped": "Left to the live session", "resume.finished": "Resumed", "resume.manual": "Resumed by hand", "resume.failed": "Resume failed" },
};

async function renderSettings() {
  const cfg = S.config = await api("GET", "/api/config");
  const [hooks, verify, rsAll, spaces, tokens] = await Promise.all([api("GET", "/api/webhooks"), api("GET", "/api/events/verify"),
    api("GET", "/api/resumer"), cfg.admin ? api("GET", "/api/spaces") : null, cfg.admin ? api("GET", "/api/tokens") : null]);
  const global = hooks.webhooks.filter((w) => !w.decision_id);
  const w = cfg.webhook;
  const resumers = rsAll.resumers || [];
  $("#main").innerHTML = `<div class="page narrow settings">
    <div class="settings-head"><h1 class="d-title">Settings</h1><p>Spaces, the machines that use them, where events go, and the audit log.</p></div>
    ${cfg.admin ? spacesSetting(spaces.spaces) + machinesSetting(cfg, tokens.tokens, resumers) : sharedTokenSetting(cfg, resumers)}
    <section class="setting">
      <header><h2>Version</h2><p>The code this server runs. Machines whose <code>decide</code> was installed from it follow it by themselves.</p></header>
      <dl class="kv" style="font-size:13.5px;gap:8px 24px;margin:0">
        <dt>Commit</dt><dd>${cfg.commit ? `${commitHtml(cfg.commit)}<div class="muted small">committed <span title="${esc(fullTime(cfg.commit.date))}">${ago(cfg.commit.date)}</span></div>` : `<span class="muted">Not recorded: this code came without its git history</span>`}</dd>
        <dt>Build</dt><dd><code>${esc(cfg.build)}</code> <span class="muted">· Decisions ${esc(cfg.version)}</span></dd>
        ${cfg.update ? `<dt>Updates</dt><dd>Follows ${cfg.update.follow === "main" ? "the main branch" : "the releases"} of <code>${esc(cfg.update.upstream)}</code> <span class="muted">· ${esc(cfg.update.state)}, checked <span title="${esc(fullTime(cfg.update.checked))}">${ago(cfg.update.checked)}</span></span><div class="muted small" style="white-space:pre-line">${esc(cfg.update.detail)}</div></dd>` : ""}
      </dl>
    </section>
    <section class="setting">
      <header><h2>Global webhooks</h2><p>Receive events for every decision and goal${S.space ? ` in <strong>${esc(S.space)}</strong>` : ""}, e.g. to notify Slack or sync another app. Agents set per-decision webhooks themselves.</p></header>
      <div>
        <div class="panel">${webhookTable(global)}</div>
        <form class="hook-form panel" id="add-global-hook"><h3 class="form-title">Add a webhook</h3>
          <label class="lf">Endpoint URL<input class="input" name="url" type="url" placeholder="https://example.com/hooks/decisions" required></label>
          <fieldset><legend>Events</legend><div class="event-groups">
            ${Object.entries(HOOK_EVENTS).map(([group, evs]) => `<div class="event-group"><div class="eg-title">${group}</div>
              ${Object.entries(evs).map(([e, label]) => `<label class="event-pick"><input type="checkbox" name="events" value="${e}" ${cfg.default_webhook_events.includes(e) ? "checked" : ""}><span>${label}<code>${e}</code></span></label>`).join("")}</div>`).join("")}
          </div></fieldset>
          <label class="check-label small"><input type="checkbox" name="ack"> Re-fire every ${w.refire_interval}s until acknowledged</label>
          <div><button class="btn primary">${icon("plus", 15)}Add webhook</button></div>
        </form>
      </div>
    </section>
    <section class="setting">
      <header><h2>Delivery policy</h2><p>Set in <code>~/.config/decisions/config.toml</code> or <code>DECISIONS_WEBHOOK_*</code> env vars.</p></header>
      <dl class="kv" style="font-size:13.5px;gap:8px 24px;margin:0">
        <dt>Retries</dt><dd>Exponential backoff, ${w.backoff_base}s × 2ⁿ, at most ${w.backoff_max}s apart</dd>
        <dt>Attempts</dt><dd>${w.max_attempts || "Unlimited"}</dd>
        <dt>Timeout</dt><dd>${w.timeout}s per request</dd>
        <dt>Acknowledgement</dt><dd>${w.require_ack ? "Every delivery" : "Webhooks created with <code>require_ack</code>"} re-fires every ${w.refire_interval}s until acknowledged via <code>ack_url</code></dd>
      </dl>
    </section>
    <section class="setting">
      <header><h2>Audit log</h2><p>Events are append-only: the database rejects updates and deletes. Each space has its own SHA-256 hash chain.</p></header>
      <div>${Object.entries(verify.chains).map(([space, c], _, all) => `<div class="status-row" style="margin-top:0">${c.ok ? `<span class="badge ok">Intact</span>` : `<span class="badge failed">Broken</span>`}
          ${multiSpace() || all.length > 1 ? `<strong>${space === "*" ? "server" : esc(space)}</strong>` : ""}
          ${c.ok ? `<span>${c.events} event${c.events === 1 ? "" : "s"} · head <code>${esc(c.head.slice(0, 16))}…</code></span>`
                 : `<span>Fails verification at event #${c.broken_at}</span>`}</div>`).join("") || `<span class="muted">No events yet.</span>`}</div>
    </section>
  </div>`;
  $("#main").querySelectorAll("details.omenu").forEach((el) => el.addEventListener("toggle", () => {
    if (!el.open) return;
    placeMenu(el);
    el.querySelector(".menu button")?.focus();
  }));
  $("#add-space")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const body = { name: f.get("name").trim() };
    if (f.get("days") !== "") body.deadline_days = Number(f.get("days"));
    try { await api("POST", "/api/spaces", body); toast(`Created space ${body.name}`); await spacesChanged(); } catch (err) { fail(err); }
  });
  $("#add-token")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    try { showToken(await api("POST", "/api/tokens", { name: f.get("name").trim(), space: f.get("space") }), "created"); renderSettings(); }
    catch (err) { fail(err); }
  });
  $("#add-global-hook").onsubmit = async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const body = { url: f.get("url"), events: f.getAll("events") };
    if (!body.events.length) return toast("Pick at least one event", { error: true });
    if (f.get("ack")) body.require_ack = true;
    if (S.space) body.space = S.space;  // otherwise it hears every space this token sees
    try {
      const sub = await api("POST", "/api/webhooks", body);
      const copyIt = await ask({ title: "Webhook created", body: `<p>Its signing secret is shown only this once. Verify <code>X-Decisions-Signature</code> with it.</p>
        <pre class="install-cmd">${esc(sub.secret)}</pre>`, ok: "Copy secret", cancel: "Close" });
      if (copyIt !== null) copy(sub.secret, "signing secret");
      renderSettings();
    } catch (err) { fail(err); }
  };
}

const installCommand = (cfg, token) => `curl -fsSL ${cfg.install_url} | sh` + (token ? ` -s -- --token ${token}` : "");

// Spaces separate contexts (work, private, …). Each machine gets its own token for one space.
const SPACE_COLORS = ["indigo", "teal", "orange", "pink", "green", "purple", "blue", "slate"];
function spacesSetting(spaces) {
  return `<section class="setting">
    <header><h2>Spaces</h2><p>Hard boundaries between contexts. A machine's token sees only its space, so work agents never see private decisions. Each has a color, which the app wears while you're in it. Use tags for topics within a space.</p></header>
    <div>
      <div class="panel"><div class="table-scroll stack"><table class="plain"><tr><th>Space</th><th>Color</th><th>Decisions</th><th>Deadline</th><th>Machines</th><th><span class="sr-only">Actions</span></th></tr>
        ${spaces.map((sp) => `<tr><td><strong>${esc(sp.name)}</strong></td>
          <td data-th="Color" class="nowrap"><span class="swatches" role="group" aria-label="Color of ${esc(sp.name)}">${SPACE_COLORS.map((c) =>
            `<button class="swatch" data-accent="${c}" data-action="space-color" data-id="${esc(sp.name)}" data-color="${c}" aria-pressed="${sp.color === c}" aria-label="${c}" title="${c[0].toUpperCase()}${c.slice(1)}"></button>`).join("")}</span></td>
          <td data-th="Decisions" class="nowrap">${sp.decisions}${sp.open ? ` <span class="muted">· ${sp.open} open</span>` : ""}</td>
          <td data-th="Deadline" class="nowrap"><button class="btn small ghost cell-edit" data-action="space-deadline" data-id="${esc(sp.name)}" data-days="${sp.deadline_days ?? ""}" title="Change the deadline${sp.deadline_days === null ? " (now the server's deadline_days)" : ""}">${sp.effective_deadline_days ? `${sp.effective_deadline_days} days` : "None"}${sp.deadline_days === null ? ` <span class="muted">· default</span>` : ""}${icon("pencil", 12)}</button></td>
          <td data-th="Machines">${sp.tokens}</td>
          <td class="act" style="text-align:right;width:1%">${spaces.length > 1 ? `<button class="icon-btn danger" data-action="delete-space" data-id="${esc(sp.name)}" data-decisions="${sp.decisions}" data-tokens="${sp.tokens}" title="Delete ${esc(sp.name)}" aria-label="Delete ${esc(sp.name)}">${icon("x", 14)}</button>` : ""}</td></tr>`).join("")}</table></div>
        <form class="form-row" id="add-space" style="margin-top:14px">
          <label class="lf grow">New space<input class="input" name="name" required pattern="[a-z0-9][a-z0-9_\-]{0,39}" autocapitalize="none" autocorrect="off" spellcheck="false" placeholder="e.g. work" title="Lowercase letters, digits, - and _"></label>
          <label class="lf">Deadline (days)<input class="input" name="days" type="number" min="0" step="any" placeholder="${esc(S.config.deadline_days)}"></label>
          <button class="btn">${icon("plus", 15)}Create space</button></form></div>
    </div>
  </section>`;
}

// A commit, as its short hash and message. `dirty`: a checkout with changes to the code that aren't committed.
const commitHtml = (c) => `<span class="commit" title="${esc(c.subject)}\n${esc(c.hash)}${c.dirty ? ", plus uncommitted changes" : ""}"><code>${esc(c.hash.slice(0, 7))}${c.dirty ? "+" : ""}</code> <span class="subject">${esc(c.subject)}</span></span>`;

// The commit a machine's decide is, under its name. A machine keeps the commit it was installed from while later
// ones leave the code as it is (the build), so it can name an older commit than the server and still run its code.
const machineCommit = (cfg, r) => !r.commit ? ""
  : `<div class="muted small machine-commit">${commitHtml(r.commit)}${r.build === cfg.build && cfg.commit && r.commit.hash !== cfg.commit.hash ? `<span class="nowrap">· same code as the server</span>` : ""}</div>`;

// The same where there's a line per machine and no room for the message: it's the hash's title.
const commitChip = (r) => r.commit ? ` <code title="${esc(r.commit.subject)}">${esc(r.commit.hash.slice(0, 7))}${r.commit.dirty ? "+" : ""}</code>` : "";

// A resumer on other code than the server's. One installed from the server updates itself within a minute of
// the server changing, so this shows for longer only on a machine that runs decide from a checkout, or can't update.
const behind = (cfg, r) => r.online && r.build && r.build !== cfg.build
  ? ` <span class="muted" title="Its decide is build ${esc(r.build)}; this server runs ${esc(cfg.build)}. A machine installed from this server updates itself; on others, run decide update.">other version</span>` : "";

function machinesSetting(cfg, tokens, resumers) {
  const spaces = cfg.spaces.map((s) => s.name);
  const shown = new Set(tokens.map((t) => t.resumer && `${t.id} ${t.resumer.machine}`));
  const others = resumers.filter((r) => !shown.has(`${r.token} ${r.machine}`));
  return `<section class="setting">
    <header><h2>Machines</h2><p>Each machine gets its own token for one space. Its install command sets up the <code>decide</code> CLI, the agent skill and the resumer, so agent sessions pick back up when you decide.</p>
      <p>A machine that asks for <a href="/feedback" data-nav>feedback</a> has its resumer fork each session in which <code>decide</code> commands failed, once everything it waited on has happened, and ask the fork which of them were Decisions' doing.</p></header>
    <div>
      <div class="panel">${tokens.length ? `<div class="table-scroll stack"><table class="plain"><tr><th>Machine</th>${multiSpace() ? "<th>Space</th>" : ""}<th class="nowrap">Last used</th><th>Resumer</th><th>Feedback</th><th><span class="sr-only">Actions</span></th></tr>
        ${tokens.map((t) => `<tr><td><strong>${esc(t.name)}</strong><div class="muted small mono">${esc(t.id)}</div></td>
          ${multiSpace() ? `<td data-th="Space" class="nowrap">${spaceDot(t.space)}${esc(t.space)}</td>` : ""}
          <td data-th="Last used" class="nowrap">${t.last_used_at ? `<span title="${esc(fullTime(t.last_used_at))}">${ago(t.last_used_at)}</span>` : `<span class="muted">Never</span>`}${t.rolled_at ? `<div class="muted small">rolled ${ago(t.rolled_at)}</div>` : ""}</td>
          <td data-th="Resumer">${t.resumer ? `<span class="item"><span class="live ${t.resumer.online ? "on" : "off"}"></span><span class="host">${esc(t.resumer.machine)}</span>${behind(cfg, t.resumer)}</span>${machineCommit(cfg, t.resumer)}` : `<span class="muted">Not seen</span>`}</td>
          <td data-th="Feedback"><label class="check-label small nowrap" title="Ask this machine's sessions for feedback on Decisions once everything they waited on has happened"><input type="checkbox" data-action="token-feedback" data-id="${t.id}" data-name="${esc(t.name)}" ${t.feedback ? "checked" : ""}>Ask sessions</label></td>
          <td class="act" style="text-align:right;width:1%">${machineMenuHtml(t, spaces.length > 1)}</td></tr>`).join("")}</table></div>`
        : `<div class="muted small">No machine tokens yet. Connect one below.</div>`}
        <form class="form-row" id="add-token" style="margin-top:14px">
          <label class="lf grow">Connect a machine<input class="input" name="name" required maxlength="60" placeholder="e.g. work laptop"></label>
          <label class="lf">Space<select class="input" name="space">${spaces.map((n) => `<option ${n === S.space ? "selected" : ""}>${esc(n)}</option>`).join("")}</select></label>
          <button class="btn primary">${icon("plus", 15)}Create token</button></form>
      </div>
      ${others.length ? `<div class="status-row"><span class="muted">Other resumers</span>
        ${others.map((r) => `<span class="item"><span class="live ${r.online ? "on" : "off"}"></span>${esc(r.machine)} <span class="muted">${r.token ? "" : "admin token · "}${r.online ? "online" : "offline"}</span>${commitChip(r)}${behind(cfg, r)}${r.online ? "" : `<button class="icon-btn" data-action="forget-resumer" data-id="${esc(r.machine)}" title="Remove ${esc(r.machine)} from this list" aria-label="Remove ${esc(r.machine)}">${icon("x", 13)}</button>`}</span>`).join("")}</div>` : ""}
      ${cfg.auth ? `<div class="form-row" style="margin-top:12px"><button class="btn small ghost" data-action="copy-gui-link">${icon("link", 14)}Copy GUI sign-in link</button></div>
        <p class="hint">The sign-in link holds the admin token, which sees and manages every space. Give machines their own token instead.</p>`
        : `<p class="hint">Auth is off: anyone who can reach the server sees everything, and a token only picks the space new decisions go to. To accept other machines safely, run the server with <code>host = "0.0.0.0"</code> and a <code>token</code>; <code>decide server install --host 0.0.0.0</code> sets both.</p>`}
    </div>
  </section>`;
}

function machineMenuHtml(t, canMove) {
  const data = `data-id="${t.id}" data-name="${esc(t.name)}" data-in="${esc(t.space)}"`;
  return `<details class="omenu">
    <summary class="omenu-btn icon-only" aria-label="Actions for ${esc(t.name)}" title="Actions">${icon("more", 16)}</summary>
    <div class="menu">
      <button data-action="connect-token" ${data}>${icon("terminal", 15)}Connect command…</button>
      ${canMove ? `<button data-action="move-token" ${data}>${icon("arrow-right", 15)}Move to another space…</button>` : ""}
      <button data-action="roll-token" ${data}>${icon("rotate", 15)}Roll token…</button>
      <button class="danger" data-action="revoke-token" ${data}>${icon("x", 15)}Delete…</button>
    </div></details>`;
}

// A browser signed in with a machine token can't manage tokens; it can only pass its own on.
function sharedTokenSetting(cfg, resumers) {
  return `<section class="setting">
    <header><h2>Connect a machine</h2><p>This browser uses a token for the <strong>${esc(cfg.space)}</strong> space. Machines set up with it share that token. For a token of their own, ask whoever has the admin token.</p></header>
    <div>
      <pre class="install-cmd">${esc(installCommand(cfg, cfg.auth && S.token))}</pre>
      <div class="form-row" style="margin-top:10px"><button class="btn small" data-action="copy-install">${icon("copy", 14)}Copy command</button></div>
      <div class="status-row"><span class="muted">Resumers</span>
        ${resumers.map((r) => `<span class="item"><span class="live ${r.online ? "on" : "off"}"></span>${esc(r.machine)} <span class="muted">${r.online ? "online" : "offline"}</span>${commitChip(r)}</span>`).join("") || `<span class="muted">None seen since the server started</span>`}</div>
    </div>
  </section>`;
}

async function showToken(t, verb) {
  const cmd = installCommand(S.config, t.token);
  const copyIt = await ask({ title: `Token ${verb} for ${t.name}`, body: `<p>Shown only this once. Run this on <strong>${esc(t.name)}</strong> to install <code>decide</code>, the agent skill and the resumer, connected to the <strong>${esc(t.space)}</strong> space:</p>
    <pre class="install-cmd">${esc(cmd)}</pre>
    <p class="hint">Already installed there? <code>decide connect ${esc(S.config.base_url)} --token ${esc(t.token)}</code></p>`, ok: "Copy command", cancel: "Close" });
  if (copyIt !== null) copy(cmd, "install command");
}

async function spacesChanged() {
  S.config = await api("GET", "/api/config");
  await loadList();
  renderSettings();
}

function webhookTable(hooks) {
  if (!hooks.length) return `<div class="muted small">No global webhooks yet.</div>`;
  const spaces = multiSpace() && hooks.some((h) => !h.decision_id);
  return `<div class="table-scroll stack"><table class="plain"><tr><th>URL</th>${spaces ? "<th>Space</th>" : ""}<th>Events</th><th>Ack</th><th><span class="sr-only">Actions</span></th></tr>${hooks.map((h) => `
    <tr><td class="mono">${esc(h.url)}${h.active ? "" : ` <span class="badge">Paused</span>`}</td>
    ${spaces ? `<td data-th="Space" class="small">${h.space ? esc(h.space) : "all"}</td>` : ""}
    <td data-th="Events" class="small">${esc(h.events.join(", "))}</td>
    <td data-th="Ack">${h.require_ack === null ? "default" : h.require_ack ? "required" : "no"}</td>
    <td style="text-align:right;white-space:nowrap">
      <button class="btn small ghost" data-action="toggle-hook" data-id="${h.id}" data-active="${h.active}">${h.active ? "Pause" : "Resume"}</button>
      <button class="btn small ghost danger" data-action="delete-hook" data-id="${h.id}">Delete</button></td></tr>`).join("")}</table></div>`;
}

// ------------------------------------------------------------------ decision page

// Re-rendering replaces the DOM; put focus (and the caret) back on the equivalent element.
function focusKey(el) {
  if (!el || el === document.body || !el.tagName) return null;
  if (el.id) return `#${CSS.escape(el.id)}`;
  const attrs = ["data-filter", "data-part", "data-set", "data-action", "data-id", "data-key", "data-value", "data-pick", "data-sort", "data-status", "data-space", "data-color", "name", "value"]
    .filter((a) => el.hasAttribute(a));
  if (!attrs.length) return null;
  return el.tagName.toLowerCase() + attrs.map((a) => `[${a}="${CSS.escape(el.getAttribute(a))}"]`).join("");
}
function withFocus(fn) {
  const el = document.activeElement;
  const key = focusKey(el);
  let caret = null;
  try { if (isTyping(el) && el.selectionStart != null) caret = [el.selectionStart, el.selectionEnd]; } catch {}
  fn();
  if (!key || document.activeElement === el && el.isConnected) return;
  const again = document.querySelector(key);
  if (!again) return;
  again.focus({ preventScroll: true });
  if (caret) try { again.setSelectionRange(...caret); } catch {}
}

function crumbsHtml(d) {
  return `<nav class="crumbs" aria-label="Breadcrumb"><a href="/" data-nav class="muted">Decisions</a>${icon("chevron", 14)}<span>${esc(d.id)}</span></nav>`;
}

// How many to pick, as the rule over the options and as what's still needed while nothing is picked.
function pickWords(min, max) {
  if (max === 1) return min ? { rule: "Pick one", need: "Pick an option" } : { rule: "Pick one or none", need: "Nothing selected" };
  if (max === null) return min ? { rule: `Pick ${min} or more`, need: `Pick at least ${min}` } : { rule: "Pick any number", need: "Nothing selected" };
  const range = min === max ? `${min}` : `${min}–${max}`;
  return { rule: `Pick ${range}`, need: `Pick ${range}` };
}

function renderDecision() {
  const d = S.d;
  if (d.status !== "open") return renderClosed(d);
  const u = ui();
  const parts = partition();
  const { metas, visible, filtered, excluded } = parts;
  // Cards by default for images, and on phones where a wide table would scroll sideways.
  const view = u.view || (d.options.some((o) => o.image) || narrow.matches ? "cards" : "table");
  const single = d.max_select === 1;
  const { rule } = pickWords(d.min_select, d.max_select);

  const main = $("#main");
  const scroll = main.scrollTop;
  const html = `<div class="page">
    ${crumbsHtml(d)}
    ${headerHtml(d)}
    <div id="deadline-card">${deadlineHtml(d)}</div>
    <div id="resume-card">${resumeHtml(d)}</div>
    ${waitsHtml(d)}
    ${goalGoneHtml(d)}
    <div id="deps-panel">${depsHtml(d)}</div>
    <section class="block" aria-labelledby="opts-h">
      <div class="block-head">
        <h2 id="opts-h">Options</h2><span class="count">${visible.length} of ${d.options.length} in play</span>
        <span class="spacer"></span>
        <span class="pick-rule">${rule}</span>
        <div class="seg" role="group" aria-label="View"><button data-action="view" data-view="table" class="${view === "table" ? "on" : ""}" aria-pressed="${view === "table"}">${icon("table", 14)}Table</button><button data-action="view" data-view="cards" class="${view === "cards" ? "on" : ""}" aria-pressed="${view === "cards"}">${icon("grid", 14)}Cards</button></div>
      </div>
      ${d.options.length ? filtersHtml(parts) : `<div class="panel muted">No options yet. ${esc(d.source || "The requester")} can add them, or add your own.</div>`}
      ${view === "table" ? tableHtml(parts, single) : cardsHtml(parts, single)}
      ${suggestHtml(d)}
      ${filtered.length ? `<details class="subtle-list" ${u.openFiltered ? "open" : ""} data-key="openFiltered"><summary>Hidden by filters (${filtered.length})</summary>
        <div class="mini-opts">${filtered.map((o) => miniHtml(o, "filtered")).join("")}</div></details>` : ""}
      ${excluded.length ? `<details class="subtle-list" ${u.openExcluded ? "open" : ""} data-key="openExcluded"><summary>Ruled out (${excluded.length})</summary>
        <div class="mini-opts">${excluded.map((o) => miniHtml(o, "excluded")).join("")}</div></details>` : ""}
      ${asksHtml(d)}
      ${d.options.length ? decideBarHtml(d, single, parts) : ""}
    </section>
    <div class="cols">
      <section class="block">${attrRequestHtml(d, metas)}</section>
      <section class="block" id="listeners-panel">${listenersHtml(d)}</section>
    </div>
    <section class="block">${activityHtml(d)}</section>
  </div>`;
  const swiped = $(".filters")?.scrollLeft;
  withFocus(() => {
    main.innerHTML = html;
    main.scrollTop = scroll;
    if (swiped) $(".filters")?.scrollTo(swiped, 0);
    bindDecision();
  });
  hydrateVisuals(main);
  syncPopModal();
  const shown = `${visible.length} of ${d.options.length} options shown`;
  if (S.lastShown && S.lastShown !== shown && S.lastShownId === d.id) announce(shown);
  S.lastShown = shown; S.lastShownId = d.id;
}

// Closed decisions (resolved, expired, cancelled) lead with the outcome, followed by the full
// record read-only: context, every option with its attributes, and the activity log. Reopen to change it.
function renderClosed(d) {
  const r = d.resolution;
  const others = S.list.filter((x) => actionable(x) && x.id !== d.id && inSpace(x)).sort(byImportance);
  const main = $("#main");
  const scroll = main.scrollTop;
  const html = `<div class="page narrow">
    ${crumbsHtml(d)}
    <h1 class="d-title">${esc(d.title)}</h1>
    <div class="d-sub">${subHtml(d)}</div>
    ${towardHtml(d)}
    ${issuesHtml("decision", d)}
    ${outcomeHtml(d)}
    ${outdatedHtml(d)}
    ${asksHtml(d)}
    <div id="resume-card">${resumeHtml(d)}</div>
    <div class="closed-actions">
      ${r ? `<button class="btn primary" data-action="copy-provenance" title="Copy the choice, reason and link, e.g. for a commit message or PR">${icon("copy", 15)}Copy decision record</button>` : ""}
      <button class="btn" data-action="export-md" title="Copy or download it as markdown, with the parts you choose">Export…</button>
      <button class="btn ${r ? "ghost" : "primary"}" data-action="reopen">${icon("rotate", 15)}Reopen</button>
      ${d.goals.length ? "" : `<button class="btn ghost" data-action="add-goal" title="Link it to the goal it was a step toward">${icon("target", 15)}Goal…</button>`}
      <span class="spacer"></span>
      ${others.length ? `<a class="btn ghost" href="/d/${esc(others[0].id)}" data-nav title="${esc(others[0].title)}">Next open: ${esc(others[0].id)}${icon("arrow-right", 15)}</a>` : ""}
    </div>
    ${d.context || d.visuals.length || linksHtml(d) ? `<section class="block"><div class="block-head"><h2>Context</h2></div>
      ${contextHtml(d, true)}${linksHtml(d)}</section>` : ""}
    ${depsHtml(d)}
    ${d.options.length ? `<section class="block">${closedOptionsHtml(d)}</section>` : ""}
    <section class="block" id="listeners-panel">${listenersHtml(d)}</section>
    <section class="block">${activityHtml(d)}</section>
  </div>`;
  withFocus(() => {
    main.innerHTML = html;
    main.scrollTop = scroll;
    bindComments(`/api/decisions/${d.id}`, act);
  });
  hydrateVisuals(main);
  bindTagInput("decision");
}

function outcomeHtml(d) {
  if (d.status === "resolved" && d.resolution) {
    const r = d.resolution;
    const picked = d.selected_options.map((o) => esc(o.label)).join(", ") || "<em>Nothing</em>";
    return `<div class="outcome">${icon("check-circle", 20)}<div style="flex:1;min-width:0">
      <div class="o-label">Decided</div>
      <div class="o-pick">${picked}</div>
      <div class="note" title="${esc(fullTime(r.resolved_at))}">by ${esc(r.resolved_by)} · ${ago(r.resolved_at)}</div>
      <div class="reason"><h3>Reason</h3>${r.note ? md(r.note) : `<span class="muted">No reason given.</span>`}</div></div></div>`;
  }
  if (d.status === "cancelled") {
    const ev = [...S.events].reverse().find((e) => e.type === "decision.cancelled");
    return `<div class="outcome cancelled">${icon("ban", 20)}<div>
      <div class="o-label">Cancelled</div>
      <div class="o-pick">${ev?.actor === "dependency" ? esc(ev.data.note) : `Withdrawn without a choice${ev?.data.note ? `: “${esc(ev.data.note)}”` : ""}`}</div>
      ${ev ? `<div class="note" title="${esc(fullTime(ev.ts))}">by ${esc(ev.actor)} · ${ago(ev.ts)}</div>` : ""}</div></div>`;
  }
  const days = deadlineDays(d), f = d.fallback;
  return `<div class="outcome expired">${icon("clock", 20)}<div>
    <div class="o-label">Expired</div>
    <div class="o-pick">Nobody decided before the deadline${d.due_at ? ` (<span title="${esc(fullTime(d.due_at))}">${ago(d.due_at)}</span>)` : ""}, so the requester ${f?.option && !f.excluded ? `went with its fallback: ${esc(f.label)}` : "carried on without it"}.</div>
    ${f?.note ? `<div class="note">${esc(f.note)}</div>` : ""}
    ${d.due_reason ? `<div class="note">Best before then: ${esc(d.due_reason)}</div>` : ""}
    <div class="note">Reopen to decide after all${isHigh(d) ? "; high priority, so it then stays open until you do" : days ? `; that starts a new ${days}-day deadline` : ""}.</div></div></div>`;
}

// How much it matters. While it's open, you can say so yourself: the agent only guessed.
function priorityChip(d) {
  const high = isHigh(d);
  if (d.status !== "open") return high ? `<span class="chip priority high">${icon("flag", 12)}High priority</span>` : "";
  return `<button class="chip priority ${d.priority}" data-action="priority" aria-pressed="${high}" title="${high ? "Make it normal priority: it expires again if you don't answer" : "Make it high priority: it goes first, and doesn't expire just because you haven't answered"}">${icon("flag", 12)}${high ? "High priority" : "Normal priority"}</button>`;
}

function subHtml(d) {
  const sep = `<span class="sep" aria-hidden="true">·</span>`;
  return `<button class="chip id" data-action="copy-ref" title="Copy a markdown link for Slack or Linear">${esc(d.id)}${icon("copy", 12)}</button>
    <span class="chip status ${d.status} ${urgency(d)}">${statusIcon(d, 12)}${d.status}</span>
    ${priorityChip(d)}
    ${spaceChip(d)}
    <span>${d.source ? `from <strong>${esc(d.source)}</strong> ${sep} ` : ""}<span title="${esc(fullTime(d.created_at))}">created ${ago(d.created_at)}</span></span>
    ${tagsHtml("decision", d.tags, "Topics like business, product or tech: the map filters on them, along with the tags of its goals")}`;
}

// Tags on a goal or decision: chips that remove themselves, then "+ tag", an input while adding.
function tagsHtml(kind, tags, hint) {
  return `${tags.map((t) => `<span class="chip tag">#${esc(t)}<button class="chip-x" data-action="remove-tag" data-kind="${kind}" data-tag="${esc(t)}" aria-label="Remove #${esc(t)}" title="Remove">${icon("x", 12)}</button></span>`).join("")}
    ${S.addingTag ? `<input class="tag-input" id="tag-input" data-kind="${kind}" autocapitalize="none" autocorrect="off" spellcheck="false" placeholder="business, tech…" aria-label="New tags, comma-separated" autocomplete="off">`
      : `<button class="chip add-tag" data-action="add-tag" data-kind="${kind}" title="${esc(hint)}">${icon("plus", 12)}tag</button>`}`;
}

const tagged = (kind) => kind === "goal"
  ? { tags: S.goal.tags, render: renderGoal, save: (tags, okMsg) => goalAct(() => api("PATCH", `/api/goals/${S.goal.id}`, { tags }), okMsg) }
  : { tags: S.d.tags, render: renderDecision, save: (tags, okMsg) => act(() => api("PATCH", `/api/decisions/${S.d.id}`, { tags }), okMsg) };

// Enter adds and stays open for the next tag; Escape, or leaving it empty, closes it.
function bindTagInput(kind) {
  const input = $("#tag-input");
  if (!input) return;
  input.focus();
  let done = false;
  const finish = async (more) => {
    if (done) return;
    done = true;
    const t = tagged(kind);
    const add = [...new Set(input.value.split(",").map((x) => x.trim().replace(/^#/, "")).filter((x) => x && !t.tags.includes(x)))];
    S.addingTag = more && !!input.value.trim();
    if (!add.length || !await t.save([...t.tags, ...add])) { S.addingTag = false; t.render(); }
  };
  input.onkeydown = (e) => {
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    else if (e.key === "Escape") { e.stopPropagation(); input.value = ""; finish(false); }
  };
  input.onblur = () => finish(false);
}

function linksHtml(d) {
  const links = d.links.map((l) => `<a class="chip" href="${esc(l.url)}" target="_blank" rel="noopener">${icon("external", 12)}${esc(l.title || l.url.replace(/^https?:\/\//, "").slice(0, 50))}</a>`).join("");
  const meta = Object.entries(d.metadata).filter(([, v]) => typeof v !== "object").slice(0, 8)
    .map(([k, v]) => `<span class="chip" title="metadata">${esc(k)}: ${esc(String(v).slice(0, 40))}</span>`).join("");
  return links || meta ? `<div class="links">${links}${meta}</div>` : "";
}

// Read-only comparison: picked options first, then the rest, then ruled-out ones with their reason.
function closedOptionsHtml(d) {
  const metas = attrKeys(d).map((k) => attrMeta(d, k)).filter((m) => m.type !== "image");
  const chosen = new Set(d.resolution?.selected || []);
  const rank = (o) => (chosen.has(o.id) ? 0 : o.excluded ? 2 : 1);
  const opts = [...d.options].sort((a, b) => rank(a) - rank(b));
  const excludedCount = d.options.filter((o) => o.excluded).length;
  const head = `<div class="block-head"><h2>Options</h2><span class="count">${d.options.length} considered${excludedCount ? `, ${excludedCount} ruled out` : ""}</span></div>`;
  if (narrow.matches) return head + `<div class="cards readonly">${opts.map((o) => `
    <div class="card ${chosen.has(o.id) ? "selected" : ""} ${o.excluded ? "excluded" : ""}">
      ${optImgHtml(o, "hero")}
      <div class="body">${chosen.has(o.id) ? `<span class="sel-badge">${icon("check", 13)}Selected</span>` : ""}<div class="top"><div class="opt-label">${o.url ? `<a href="${esc(o.url)}" target="_blank" rel="noopener">${esc(o.label)}</a>` : esc(o.label)}${suggestedTag(o)}</div></div>
        ${o.description ? `<div class="opt-desc">${esc(o.description)}</div>` : ""}
        ${o.excluded ? `<div class="opt-desc">Ruled out${o.exclude_reason ? `: ${esc(o.exclude_reason)}` : ""}</div>` : ""}
        ${metas.length ? `<dl>${metas.map((m) => `<dt>${esc(m.label)}</dt><dd class="${o.attributes[m.key] == null ? "missing" : ""}">${cellHtml(o.attributes[m.key], m, o.attribute_meta[m.key])}</dd>`).join("")}</dl>` : ""}</div>
    </div>`).join("")}</div>`;
  return `${head}
    <div class="table-wrap"><table class="opts readonly${metas.length ? "" : " bare"}">
      <thead><tr><th class="check"><span class="sr-only">Picked</span></th><th class="label">Option</th>${metas.map((m) => `<th class="${m.type === "number" ? "num" : ""}" title="${esc(m.def.description || "")}">${esc(m.label)}</th>`).join("")}</tr></thead>
      <tbody>${opts.map((o) => `
        <tr class="${chosen.has(o.id) ? "selected" : ""} ${o.excluded ? "excluded" : ""}">
          <td class="check">${chosen.has(o.id) ? `<span class="picked" title="Picked">${icon("check-circle", 18)}</span>` : ""}</td>
          <td class="label">${optImgHtml(o, "thumb")}
            <div class="opt-label">${o.url ? `<a href="${esc(o.url)}" target="_blank" rel="noopener">${esc(o.label)}</a>` : esc(o.label)}${suggestedTag(o)}${chosen.has(o.id) ? `<span class="sr-only"> (picked)</span>` : ""}</div>
            ${o.description ? `<div class="opt-desc">${esc(o.description)}</div>` : ""}
            ${o.excluded ? `<div class="opt-desc">Ruled out${o.exclude_reason ? `: ${esc(o.exclude_reason)}` : ""}</div>` : ""}</td>
          ${metas.map((m) => {
            const v = o.attributes[m.key];
            return `<td class="${v == null ? "missing" : ""} ${typeof v === "number" ? "num" : ""}">${cellHtml(v, m, o.attribute_meta[m.key])}</td>`;
          }).join("")}
        </tr>`).join("")}</tbody></table></div>`;
}

function headerHtml(d) {
  if (S.editing) {
    return `<form class="edit-form" id="edit-form">
      <label class="lf">Title<input class="input" name="title" value="${esc(d.title)}" style="font-size:16px;font-weight:600;height:40px"></label>
      <label class="lf">Context <span style="font-weight:400">(markdown)</span><textarea class="input" name="context">${esc(d.context)}</textarea></label>
      <div class="form-row"><button class="btn primary">Save</button><button type="button" class="btn ghost" data-action="cancel-edit">Cancel</button></div>
    </form>`;
  }
  return `<div class="d-head">
      <div class="d-top"><h1 class="d-title">${esc(d.title)}</h1>
      <div class="d-actions">
        <button class="btn small" data-action="export-md" title="Copy or download it as markdown, with the parts you choose">${icon("copy", 14)}Export…</button>
        <button class="btn small ghost" data-action="edit">${icon("pencil", 14)}Edit</button>
        ${d.goals.length ? "" : `<button class="btn small ghost" data-action="add-goal" title="Link it to the goal it's a step toward">${icon("target", 14)}Goal…</button>`}
        <button class="btn small ghost" data-action="add-dep" title="Lock this until another decision is made">${icon("link", 14)}Depends on…</button>
        <button class="btn small ghost danger" data-action="cancel-decision" title="Withdraw it without picking anything">${icon("ban", 14)}Cancel</button>
      </div></div>
      <div class="d-sub">${subHtml(d)}</div>
      ${towardHtml(d)}
      ${issuesHtml("decision", d)}
    </div>
    ${contextHtml(d)}
    ${linksHtml(d)}`;
}

// A decision's context and what it shows: a visual its markdown places with ![caption](path) is shown there,
// one an option shows is shown with the option, and the others follow the context.
function contextHtml(d, flush) {
  const of = `decisions/${d.id}`, byPath = new Map(d.visuals.map((v) => [v.path, v])), placed = new Set();
  const text = md(d.context, (path, alt) => {
    const v = byPath.get(path);
    if (!v) return null;
    placed.add(path);
    return visualHtml(alt ? { ...v, caption: alt } : v, of, true);
  });
  const shownByOptions = new Set(d.options.map((o) => o.image));
  const rest = d.visuals.filter((v) => !placed.has(v.path) && !shownByOptions.has(v.path));
  return (text ? `<div class="context"${flush ? ` style="margin-top:0"` : ""}>${text}</div>` : "")
    + (rest.length ? `<div class="visuals" aria-label="What the decision shows">${rest.map((v) => visualHtml(v, of)).join("")}</div>` : "");
}

// An option's picture: a link, or one of its decision's visuals (fetched with the token by hydrateVisuals).
function optImgHtml(o, cls) {
  if (!o.image) return "";
  if (/^(https?:\/\/|data:image\/)/i.test(o.image)) return `<img class="${cls}" src="${esc(o.image)}" alt="" loading="lazy">`;
  const v = S.d.visuals.find((x) => x.path === o.image);
  return v ? `<img class="${cls}" data-file="${esc(v.sha256)}" data-of="decisions/${esc(S.d.id)}" alt="">` : "";
}

// What happens without an answer, so that not answering is a choice too.
function fallbackHtml(d) {
  const f = d.fallback, who = esc(d.source || "the requester");
  const lead = d.due_at ? "If nobody decides:" : "Until you decide:";
  if (f?.option && f.excluded) return `<div class="fallback"><strong>${lead}</strong> ${who} uses its own judgement. Its fallback, ${esc(f.label)}, is ruled out.</div>`;
  if (f) return `<div class="fallback"><strong>${lead}</strong> ${[f.label, f.note].filter(Boolean).map(esc).join(". ")}</div>`;
  return d.due_at && (isHigh(d) || d.due_reason) ? `<div class="fallback"><strong>${lead}</strong> ${who} uses its own judgement.</div>` : "";
}

// Open decisions expire at their deadline, unless they're high priority with no best-before. Keep the countdown (or
// how long it has waited) and the consequence in plain view.
function deadlineHtml(d) {
  if (isWaiting(d)) return waitingHtml(d);
  if (d.status !== "open" || (!d.due_at && !isHigh(d))) return "";
  const who = esc(d.source || "the requester");
  if (!d.due_at) {
    const since = [...S.events].reverse().find((e) => ["decision.created", "decision.reopened", "decision.unblocked"].includes(e.type))?.ts || d.created_at;
    const last = [...S.events].reverse().find((e) => e.type === "decision.reminded" && e.ts >= since);
    return `<div class="callout deadline urgent">${icon("flag", 18)}
      <div class="callout-main"><div><span class="deadline-left">High priority</span> <span class="muted">· waiting for you since</span> <span title="${esc(fullTime(since))}">${esc(whenTime(since))}</span></div>
        <div class="small">It doesn't expire: ${who} waits until you decide.${last ? ` Last reminder <span title="${esc(fullTime(last.ts))}">${ago(last.ts)}</span>.` : ""}</div>
        ${fallbackHtml(d)}</div></div>`;
  }
  const days = deadlineDays(d) || 4;
  const u = isHigh(d) ? "urgent" : urgency(d) || (d.due_reason || d.fallback ? "plain" : "");
  return `<div class="callout deadline ${u || "slim"}">${icon(isHigh(d) ? "flag" : "clock", u ? 18 : 16)}
    <div class="callout-main"><div>${isHigh(d) ? `<span class="deadline-left">High priority</span> <span class="muted">·</span> ` : ""}<span class="deadline-left">${until(d.due_at) === "now" ? "Expiring now" : `${until(d.due_at)} left`}</span> <span class="muted">· ${d.due_reason ? "best before" : "until"}</span> <span title="${esc(fullTime(d.due_at))}">${esc(whenTime(d.due_at))}</span>${d.due_reason ? `<span class="muted">:</span> ${esc(d.due_reason)}` : u ? "" : `<span class="muted">,</span>`}</div>
      <div class="small">${u ? `If it's still undecided then, it expires and ${who} is notified.` : `then it expires and ${who} is notified`}</div>
      ${fallbackHtml(d)}</div>
    <div class="callout-actions">
      <button class="btn small" data-action="extend" data-days="1" title="Move the deadline a day later">${icon("plus", 14)}1 day</button>
      <button class="btn small" data-action="extend" data-days="${days}" title="Move the deadline ${days} days later">${icon("plus", 14)}${days} days</button></div>
  </div>`;
}

// A decision waiting on another can't be decided yet. Say so first, and point at the one to decide instead.
function waitingHtml(d) {
  const ups = d.depends_on.filter((x) => x.state === "waiting");
  const names = ups.map((x) => `<a href="/d/${esc(x.decision)}" data-nav>${esc(x.decision)}</a> “${esc(x.title)}”`).join(" and ");
  const only = ups.filter((x) => x.when).map((x) => ` If ${esc(x.decision)} doesn't pick ${esc(x.when_labels.join(" or "))}, this is cancelled for you.`).join("");
  return `<div class="callout waiting">${icon("lock", 18)}
    <div class="callout-main"><div><strong class="c-title">Don't worry about this yet</strong></div>
      <div class="small">It depends on ${names}, which ${ups.length > 1 ? "are" : "is"} still open. Decide that first.${only} Until then it can't be decided and won't expire.</div></div>
    <div class="callout-actions">
      <a class="btn small primary" href="/d/${esc(ups[0].decision)}" data-nav>Go to ${esc(ups[0].decision)}${icon("arrow-right", 14)}</a>
      <button class="btn small ghost" data-action="decide-anyway" title="Remove the dependency so you can decide this now">Decide anyway</button></div>
  </div>`;
}

const depLink = (x) => `<a href="/d/${esc(x.decision)}" data-nav class="dep-title">${statusIcon(x)}<span class="dep-id">${esc(x.decision)}</span><span class="dep-name">${esc(x.title)}</span></a>`;

// What happens to a decision that depends on this one, given what's selected (or was decided).
function effectOf(d, x, picked) {
  const others = (x.waiting_on || []).filter((id) => id !== d.id);
  const applies = !x.when || x.when.some((w) => picked.includes(w));
  if (x.status === "resolved") return d.status === "open" && picked.length ? ["warn", "Decided already: flagged for a second look"] : ["", "Decided"];
  if (x.status !== "open") return ["", x.status[0].toUpperCase() + x.status.slice(1)];
  if (d.status !== "open") return ["", "Open"];
  if (!picked.length) return ["", "Waits for this"];
  if (!applies) return ["bad", "Will be cancelled"];
  return others.length ? ["", `Still waits on ${others.join(", ")}`] : ["ok", "Unlocks"];
}

// Dependencies both ways: what this waits on, and what deciding it does to others.
function depsHtml(d) {
  const ups = d.depends_on || [], downs = d.affects || [];
  if (!ups.length && !downs.length) return "";
  const open = d.status === "open";
  const picked = open ? [...S.selection] : d.resolution?.selected || [];
  const label = (id) => d.options.find((o) => o.id === id)?.label || id;
  const upState = (x) => d.outdated_by?.includes(x.decision) ? ["warn", x.status === "open" ? "Reopened since" : "Changed since"]
    : x.state === "waiting" ? ["warn", "Decide this first"] : x.state === "unmet" ? ["bad", "Didn't pick it: this doesn't apply"]
    : ["ok", x.status === "resolved" ? "Decided" : `${x.status[0].toUpperCase() + x.status.slice(1)}, doesn't hold this up`];
  const row = (x, [tone, text], cond, remove) => `<div class="dep">${depLink(x)}
      ${cond ? `<span class="chip dep-cond">${cond}</span>` : ""}
      <span class="dep-effect ${tone}">${esc(text)}</span>
      ${remove ? `<button class="icon-btn" data-action="remove-dep" data-id="${esc(x.decision)}" title="Remove this dependency" aria-label="Remove the dependency on ${esc(x.decision)}">${icon("x", 14)}</button>` : ""}
      ${x.note ? `<div class="dep-note">${esc(x.note)}</div>` : ""}</div>`;
  return `<section class="block deps" aria-labelledby="deps-h"><div class="block-head"><h2 id="deps-h">Dependencies</h2></div>
    ${ups.length ? `<h3 class="dep-head">Depends on</h3>${ups.map((x) => row(x, upState(x), x.when && `only if it picks ${esc(x.when_labels.join(" or "))}`, open)).join("")}` : ""}
    ${downs.length ? `<h3 class="dep-head">Affects</h3>${downs.map((x) => row(x, effectOf(d, x, picked), x.when && `only if this picks ${esc(x.when.map(label).join(" or "))}`, false)).join("")}` : ""}
  </section>`;
}

// One line under the decide button: what picking the current selection does to decisions that depend on this one.
function effectsNote(d) {
  if (!S.selection.size || !d.affects?.length) return "";
  const picked = [...S.selection];
  const by = (tone) => d.affects.filter((x) => effectOf(d, x, picked)[0] === tone).map((x) => esc(x.decision));
  const parts = [[by("bad"), "cancels"], [by("ok"), "unlocks"], [by("warn"), "flags for a second look:"]]
    .filter(([ids]) => ids.length).map(([ids, verb]) => `${verb} <strong>${ids.join(", ")}</strong>`);
  return parts.length ? `<div class="bar-note info">${icon("link", 14)}<span>Deciding this ${parts.join(" · ")}</span></div>` : "";
}

// A decision whose upstream changed after it was made. It's left as decided, but you're asked to look again.
function outdatedHtml(d) {
  if (d.status !== "resolved" || !d.outdated_by?.length) return "";
  const ups = d.depends_on.filter((x) => d.outdated_by.includes(x.decision));
  const reopened = ups.filter((x) => x.status === "open");
  const names = ups.map((x) => `<a href="/d/${esc(x.decision)}" data-nav>${esc(x.decision)}</a> “${esc(x.title)}”`).join(" and ");
  return `<div class="callout warn">${icon("link", 18)}
    <div class="callout-main"><div><strong class="c-title">Worth a second look</strong></div>
      <div class="small">${names} changed after this was decided${reopened.length ? `, and ${reopened.length > 1 ? "they're" : "it's"} open again. Decide ${reopened.length > 1 ? "those" : "that"} first, then come back.` : ". If this still holds, confirm it. Otherwise reopen it."}</div></div>
    <div class="callout-actions">${reopened.length
      ? `<a class="btn small primary" href="/d/${esc(reopened[0].decision)}" data-nav>Go to ${esc(reopened[0].decision)}${icon("arrow-right", 14)}</a>`
      : `<button class="btn small primary" data-action="still-holds" title="Confirm the same choice without notifying its listeners again">${icon("check", 14)}Still holds</button>`}</div>
  </div>`;
}

// Sessions are resumed by the resumer on the machine they ran on.
// The server forgets resumers when it restarts: one it hasn't heard from since may just not have checked in yet.
const RESUMER_GRACE = 90;
function resumerState(rs, prefix) {
  if (rs.online) return `<span class="live on" style="display:inline-block"></span> ${prefix}online`;
  if (!rs.last_seen && rs.server_uptime < RESUMER_GRACE) return `<span class="live" style="display:inline-block"></span> ${prefix}not reconnected yet since the server restarted`;
  return `<span class="live off" style="display:inline-block"></span> ${prefix}offline${rs.last_seen ? `, last seen ${ago(rs.last_seen)}` : ""}`;
}
// Another space can have a machine of the same name, so the space it's for goes along.
const resumerOf = (machine, space) => `/api/resumer?machine=${encodeURIComponent(machine)}&space=${encodeURIComponent(space)}`;
const resumerPath = (d) => d?.resume?.machine ? resumerOf(d.resume.machine, d.space) : "/api/resumer";

// Why the resumer holds off waking a session: it's in the middle of a turn where it's open (the desktop app, a
// terminal), and a second turn beside it would work in the same conversation and files; it's open somewhere that
// doesn't say whether it is (Codex); or the resumer is still running it for something else, or started it for a
// standard and it hasn't ended.
// Has the resumer wake the session again with the latest news (`decide resume`): after a failed or skipped resume,
// one that wasn't picked up, or a proof's wake-up that was capped.
const againBtn = (id, st, primary = true) => `<button class="btn small ${primary ? "primary" : ""}" data-action="resume-again" data-id="${esc(id)}" data-seq="${st?.trigger_seq || ""}" title="The resumer on the session's machine runs it again, with the latest news">${icon("play", 14)}Resume again</button>`;
const requestedText = (st) => st.requested ? ` ${esc(st.requested.actor)} asked for it again <span title="${esc(fullTime(st.requested.ts))}">${ago(st.requested.ts)}</span>${st.requested.note ? `: “${esc(st.requested.note)}”` : ""}.` : "";

// What a run that's going on says it's doing: the latest thing it wrote, the tool call it's in and the background
// tasks it waits on, as the resumer read them from the session's transcript at its last heartbeat.
function progressHtml(st) {
  if (st?.status === "finished" && st.detail?.window && st.detail.waiting?.length)
    return `<div class="run-progress"><div>That turn is over. The session carries on by itself when this ends: ${st.detail.waiting.map((x) => `<code>${esc(x)}</code>`).join(", ")}</div></div>`;
  const p = st?.status === "started" && st.progress;
  if (!p) return "";
  const bits = [];
  if (p.asks_you) bits.push(`<div><strong>It's waiting for your answer</strong> in ${esc(st.detail?.window?.client || "the open session")}.</div>`);
  if (p.doing) bits.push(`<div>Running <code>${esc(p.doing)}</code></div>`);
  if (p.waiting?.length) bits.push(`<div>Waits on ${p.waiting.map((x) => `<code>${esc(x)}</code>`).join(", ")}</div>`);
  return `<div class="run-progress">${p.said ? `<div class="said"><span class="muted">Last wrote <span title="${esc(fullTime(p.at))}">${ago(p.at)}</span>:</span> ${esc(p.said)}</div>` : p.at ? `<div class="muted">Last active <span title="${esc(fullTime(p.at))}">${ago(p.at)}</span></div>` : ""}${bits.join("")}</div>`;
}

// Where the turn runs that a wake-up started: in the window the session is open in, or in a process of the resumer's,
// which no window shows. A second copy, opened meanwhile, wouldn't follow it.
function whereText(st) {
  const x = st?.detail || {};
  if (st?.status !== "started") return "";
  if (x.with) return ` It was at work in the background for ${esc(x.with)} (pid ${esc(x.pid)}). Follow it here.`;
  if (x.during) return ` It was in the middle of a turn in ${esc(x.window.client)} (pid ${esc(x.window.pid)}): follow it there.`;
  if (x.window) return ` It runs where the session is open, in ${esc(x.window.client)} (pid ${esc(x.window.pid)}): follow it there.`;
  return ` It runs in the background${x.pid ? ` (pid ${esc(x.pid)})` : ""}, so an open window doesn't show it. Follow it here.`;
}

// A session that was at work already heard it there, at its next step: what `resume.started` says then.
const heardAtWork = (x, who) => x.with ? `told ${who}, at work in the background for ${esc(x.with)}` :
  x.during ? `told ${who} in the middle of a turn in ${esc(x.window.client)}` : "";

const heardText = (st, agent) => st.detail?.with || st.detail?.during ? `The ${agent} session heard this ${ago(st.since)}` :
  `Resumed the ${agent} session ${ago(st.since)}`;

function queuedText(st) {
  return `Codex accepted the message ${ago(st.since)}. Follow the turn in the open thread.`;
}

function waitingText(st, agent, why = "") {
  const x = st.detail || {};
  if (x.awaiting_idle) return { text: "The resumer is waiting for Codex to finish its turn. It will queue the message when the thread is idle or resume it when it closes." };
  if (x.live?.busy) return { text: `The ${agent} session is in the middle of a turn in ${esc(x.live.client)} (pid ${esc(x.live.pid)}). It hears this at a coming step of that turn, or as soon as the turn ends${why}.` };
  if (x.told) return { told: true, text: `Told to the run that's going on in the same ${agent} session (${esc(x.told.id)}'s, pid ${esc(x.told.pid)}). It hears this at its next step${why}.` };
  if (x.live) return { live: true, text: `The ${agent} session is open in ${esc(x.live.client)}${x.live.pid ? ` (pid ${esc(x.live.pid)})` : ""}, so it isn't started a second time${why}. Copy the message and paste it into that session, then mark it resumed. Or close the session there, and it's resumed here.` };
  if (x.behind) return { text: `${x.behind.start ? `The ${agent} session started for ${esc(x.behind.id)}` : `${esc(x.behind.id)}'s resume of the same ${agent} session`} is still running (pid ${esc(x.behind.pid)}, since <span title="${esc(fullTime(x.behind.since))}">${ago(x.behind.since)}</span>). This one runs right after${why}, and tells it only what it hasn't heard.` };
  return { text: esc(x.reason || "Something else runs the session.") };
}

// A wait (`decide after`): an agent session resumed once, when everything it names is settled, with all of it.
const subjectLinks = (ids) => ids.map((id) => `<a href="/${id[0] === "G" ? "g" : "d"}/${esc(id)}" data-nav>${esc(id)}</a>`).join(", ");
function waitsHtml(x) {
  if (!x.waits?.length) return "";
  return x.waits.map((w) => {
    const others = w.subjects.filter((id) => id !== x.id);
    return `<p class="section-note wait-note">${icon("clock", 14)}<span>${esc(w.agent)} waits for this${others.length ? ` and ${subjectLinks(others)}` : ""} (${esc(w.id)}, ${w.settled.length} of ${w.subjects.length} settled), and resumes once ${others.length ? "all are" : "it's"} settled.</span></p>`;
  }).join("");
}
// What's held for a wait: the news doesn't wake the session itself; the wait tells it with the rest.
function heldParts(w, agent) {
  const left = w.subjects.filter((id) => !w.settled.includes(id)), st = w.resume_state;
  const mark = `<button class="btn small ghost" data-action="wait-mark-resumed" data-id="${esc(w.id)}" data-seq="${st.trigger_seq || ""}">Mark resumed</button>`;
  if (w.status === "waiting") return { cls: "", ic: "clock", title: `Resumes with ${esc(w.id)}`,
    text: `The ${agent} session picks back up once ${subjectLinks(left)} ${left.length > 1 ? "are" : "is"} settled too, and hears every outcome at once (${w.settled.length} of ${w.subjects.length} settled).` };
  switch (st.status) {
    case "pending": {
      const rs = S.resumer || {};
      if (Date.now() - new Date(st.since).getTime() > 60000 || !rs.online) return { cls: "bad", ic: "help", title: "Not resumed",
        text: `Everything ${esc(w.id)} waited for is settled, and the ${agent} session hasn't been picked up${rs.online ? "" : " because the resumer is offline"}.`,
        actions: `${rs.online ? againBtn(w.id, st) : ""}<button class="btn small ${rs.online ? "" : "primary"}" data-action="wait-copy-resume" data-id="${esc(w.id)}">${icon("terminal", 14)}Copy resume command</button>${mark}` };
      return { title: st.requested ? "Resuming again…" : "Resuming…", text: `Everything ${esc(w.id)} waited for is settled: starting the ${agent} session.${requestedText(st)}` };
    }
    case "started": return { title: "Agent working", text: `${heardText(st, agent)} with everything ${esc(w.id)} waited for.${whereText(st)}` };
    case "queued": return { title: "Queued in Codex", text: queuedText(st) };
    case "finished": return { cls: "ok", ic: "check-circle", title: "Agent resumed", text: `The ${agent} session heard this ${ago(st.since)}, with the rest of ${esc(w.id)}.` };
    case "manual": return { cls: "ok", ic: "check-circle", title: "Resumed manually", text: `Marked by ${esc(st.actor)} ${ago(st.since)}.` };
    case "failed": return { cls: "bad", ic: "ban", title: "Resume failed", text: `Resuming the ${agent} session with ${esc(w.id)} failed ${ago(st.since)}${st.detail?.error ? `: ${esc(st.detail.error)}` : ""}. Resume it again, or yourself.`, actions: againBtn(w.id, st) + mark };
    case "waiting": {
      const x = waitingText(st, agent, ` with ${esc(w.id)}`);
      return { cls: x.told ? "" : "warn", ic: "clock", title: x.told ? "Told the agent" : "Resume waits", text: x.text,
        actions: x.live ? `<button class="btn small primary" data-action="wait-copy-prompt" data-id="${esc(w.id)}">${icon("copy", 14)}Copy message</button>${mark}` : "" };
    }
    default: return { title: "Called off", text: `${esc(w.id)} was cancelled.` };
  }
}

// What a session the resumer runs may do: the mode it's run with, and the tools allowed besides. `held`: it runs
// unattended, with what you agreed to and no more.
function leashHtml(r, held) {
  const claude = r.agent === "claude-code", allow = [...(claude ? ["Bash(decide:*)"] : []), ...(r.allow || [])];
  const fallback = { "claude-code": "acceptEdits", codex: "workspace-write" }[r.agent];
  const mode = r.permissions ? `<code>${esc(r.permissions)}</code>${held ? ", as you agreed" : r.permissions_set ? ", set by the agent" : r.appointed ? ", as you set them" : ", as the session had them"}`
    : fallback ? `<code>${fallback}</code>, the default` : "whatever the resumer's command gives it";
  return `${mode}${allow.length ? ` · also allowed: ${allow.map((x) => `<code>${esc(x)}</code>`).join(", ")}` : ""}`;
}

// The same for what's being shown now: a turn in a window has that window's permissions, not the recorded ones.
const runLeashHtml = (r, st, held) => st?.status === "started" && st.detail?.window ? "the window's own, while the turn runs there" : leashHtml(r, held);

// ------------------------------------------------------------------ a session asks to be allowed more

// What a session runs with is what you agreed to. When the work needs more, it asks here, and goes on with what it has
// until you allow it. On an open decision the answer goes with your choice; anywhere else it's given by itself.
const withChoice = (d) => !!d.options && d.status === "open" && !isWaiting(d) && !!d.options.length;
function wantsHtml(w) {
  return [w.permissions ? `<code>${esc(w.permissions)}</code> mode` : "", ...(w.allow || []).map((x) => `<code>${esc(x)}</code>`),
    ...(w.add_dirs || []).map((x) => `<code>${esc(x.replace(/^\/(Users|home)\/[^/]+/, "~"))}</code> to work in`)].filter(Boolean).join(", ");
}
function asksHtml(subject) {
  return (subject.permission_asks || []).map((x) => {
    const session = x.for === "session", choice = withChoice(subject), on = S.allowing.has(x.id);
    const title = session ? "The session asks for more to carry this out" : `More is asked for the sessions ${esc(subject.id)} starts`;
    const wants = session ? `+ ${wantsHtml(x.wants)}` : diffHtml(x.diff);
    const after = session ? `It runs with nobody watching, so it does only what you agreed to. If you allow this, it keeps it, wherever it's resumed; no other session gets it.`
      : `Nobody watches those sessions. If you allow this, every one it starts from then on has it.`;
    return `<div class="callout asks" role="region" aria-label="Asks for more">${icon("key", 18)}
      <div class="callout-main"><div><strong class="c-title">${title}</strong> <span class="muted">· ${esc(x.asked_by)}, <span title="${esc(fullTime(x.asked_at))}">${ago(x.asked_at)}</span></span></div>
        <dl class="kv"><dt>Has</dt><dd>${x.has ? leashHtml(x.has, true) : "no sessions"}</dd><dt>Wants</dt><dd>${wants}</dd><dt>Why</dt><dd>${esc(x.why)}</dd></dl>
        ${x.declined ? `<div class="small">You declined the same <span title="${esc(fullTime(x.declined.at))}">${ago(x.declined.at)}</span>${x.declined.note ? `: “${esc(x.declined.note)}”` : ""}.</div>` : ""}
        <div class="small">${after} Without your answer it goes on with what it has.</div>
        ${choice ? `<label class="check-label"><input type="checkbox" data-action="ask-tick" data-id="${esc(x.id)}" ${on ? "checked" : ""}> Allow for this session, when I decide</label>` : ""}</div>
      <div class="callout-actions"><button class="btn small ghost" data-action="ask-decline" data-id="${esc(x.id)}">Decline…</button>
        ${choice ? "" : `<button class="btn small primary" data-action="ask-allow" data-id="${esc(x.id)}">${icon("check", 14)}Allow</button>`}</div></div>`;
  }).join("");
}

function permissionText(e) {
  const x = e.data, quote = (t) => (t ? `<div class="sub">“${esc(t)}”</div>` : "");
  const what = x.session_id ? wantsHtml(x.wants) : "more for the sessions it starts";
  switch (e.type) {
    case "permissions.asked": return `asked to be allowed ${what}${quote(x.why)}`;
    case "permissions.allowed": return `<strong>allowed</strong> ${what}${x.session_id ? `, which the session <code>${esc(x.session_id.slice(0, 8))}</code> keeps` : ""}${quote(x.note)}`;
    case "permissions.declined": return `declined ${what}${quote(x.note)}`;
    case "permissions.lapsed": return `left unanswered whether to allow ${what}: ${esc(x.because)}`;
  }
}

// Is the requesting agent going to be picked back up? One status line, one recovery action, details folded away.
function resumeHtml(d) {
  const r = d.resume, st = d.resume_state, rs = S.resumer || {};
  if (!r) return "";
  const agent = esc(r.agent || "agent");
  const where = r.machine ? ` on ${esc(r.machine)}` : "";
  const stale = st && st.status === "pending" && (Date.now() - new Date(st.since).getTime() > 60000 || !rs.online);
  const expired = st?.trigger === "decision.expired", told = st?.trigger === "decision.told";
  const upstream = st?.trigger === "dependency.edited", gone = st?.trigger === "decision.cancelled";
  // While it's open, the resumer wakes the session to fill in what you asked for, or with your comment; it resumes
  // again when you decide.
  const fill = d.status === "open" && ["options.suggested", "attributes.requested"].includes(st?.trigger);
  const again = d.status === "open" && (fill || told || upstream);
  const answered = { "permissions.allowed": " with what you allowed", "permissions.declined": " to tell it what you declined" }[st?.trigger];
  const why = answered ? answered : expired ? " to tell it this expired" : gone ? " to tell it this no longer applies" : told ? " with your comment" : fill ? " to fill in what you asked for" :
    upstream ? " to check this still fits what it depends on" : "";
  const copyBtn = (primary) => `<button class="btn small ${primary ? "primary" : ""}" data-action="copy-resume">${icon("terminal", 14)}${d.resume_command ? "Copy resume command" : "Copy session ID"}</button>`;
  let cls = "", ic = "play", title, text = "", actions = "";
  switch (st?.status === "skipped" ? "armed" : st?.status) {
    case "held": ({ cls = "", ic = "clock", title, text, actions = "" } = heldParts(st.wait, agent)); break;
    case "armed":
      if (d.status !== "open") {  // cancelled, or an outcome it wasn't told or heard live
        title = "Not resumed for this";
        text = `${st.status !== "skipped" && d.closed?.by === "dependency" ? `The ${agent} session${where} also asked the decision this depended on, and hears of both with that one` : st.status !== "skipped" && d.status === "cancelled" ? `A cancellation doesn't wake the ${agent} session${where}` : st.status === "skipped" ? `The ${agent} session${where} heard this live` : `The ${agent} session${where} wasn't told`}. It hears what you send it below, and what you decide if you reopen this${rs.online ? "" : ", once that machine's resumer is back"}.`;
      } else if (rs.online) { title = "Resumes automatically"; text = `The ${agent} session${where} picks back up when you decide or it expires.`; }
      else { cls = "warn"; ic = "help"; title = "Won't resume automatically"; text = `The resumer${where} is offline. Start it with <code>decide resumer run</code>, or resume the session yourself after deciding.`; actions = copyBtn(false); }
      break;
    case "pending":
      if (stale) { cls = "bad"; ic = "help"; title = "Not resumed"; text = `The ${agent} session${where} hasn't been picked up${why}${rs.online ? "" : " because the resumer is offline"}.${requestedText(st)}`; actions = (rs.online ? againBtn(d.id, st) : "") + copyBtn(!rs.online) + `<button class="btn small ghost" data-action="mark-resumed">Mark resumed</button>`; }
      else { title = st.requested ? "Resuming again…" : expired ? "Telling the agent it expired…" : gone ? "Telling the agent it's cancelled…" : told ? "Sending your comment…" : fill ? "Asking the agent…" : "Resuming…"; text = `Starting the ${agent} session${where}${why}.${requestedText(st)}`; }
      break;
    case "waiting": {
      const w = waitingText(st, agent, why);
      cls = w.told ? "" : "warn"; ic = "clock"; title = w.told ? "Told the agent" : "Resume waits";
      text = w.text;
      if (w.live) actions = `<button class="btn small primary" data-action="copy-resume-prompt">${icon("copy", 14)}Copy message</button><button class="btn small ghost" data-action="mark-resumed">Mark resumed</button>`;
      break;
    }
    case "started": title = told ? "Agent working on your comment" : fill ? "Agent filling in" : "Agent working"; text = `${heardText(st, agent)}${why}.${whereText(st)}`; break;
    case "queued": title = "Queued in Codex"; text = queuedText(st); break;
    case "finished": cls = "ok"; ic = "check-circle"; title = "Agent resumed";
      text = `The ${agent} session ran ${ago(st.since)}${expired ? " and heard this expired" : gone ? " and heard this no longer applies" : why} and finished.${again ? " It resumes again when you decide." : ""}`; break;
    case "failed":
      cls = "bad"; ic = "ban"; title = "Resume failed";
      text = `${ago(st.since)}${st.detail?.exit_code != null ? `, exit ${st.detail.exit_code}` : ""}${st.detail?.error ? `: ${esc(st.detail.error)}` : ""}. Resume it again, or resume the session yourself.`;
      actions = againBtn(d.id, st) + copyBtn(false) + `<button class="btn small ghost" data-action="mark-resumed">Mark resumed</button>`;
      break;
    case "manual": cls = "ok"; ic = "check-circle"; title = "Resumed manually"; text = `Marked by ${esc(st.actor)} ${ago(st.since)}.`; break;
    default: title = "Agent session attached"; text = `${agent}${where}`;
  }
  const online = resumerState(rs, "");
  return `<div class="callout resume ${cls}">${icon(ic, 18)}
    <div class="callout-main"><div><strong class="c-title">${title}</strong> <span class="muted">· ${text}</span> · ${sessionLink(r, "Session history")}</div>
      <div class="small muted">Permissions: ${runLeashHtml(r, st, d.leash)}</div>
      ${progressHtml(st?.status === "held" ? st.wait.resume_state : st)}
      <details><summary>Session details</summary><dl class="kv">
        <dt>Agent</dt><dd>${agent}</dd>
        <dt>Session</dt><dd><code>${esc(r.session_id)}</code></dd>
        ${r.cwd ? `<dt>Directory</dt><dd><code>${esc(r.cwd.replace(/^\/(Users|home)\/[^/]+/, "~"))}</code></dd>` : ""}
        ${r.add_dirs?.length ? `<dt>Also reaches</dt><dd>${r.add_dirs.map((x) => `<code>${esc(x.replace(/^\/(Users|home)\/[^/]+/, "~"))}</code>`).join(", ")}, and the directory's git worktrees</dd>` : ""}
        <dt>Resumer</dt><dd>${r.machine ? esc(r.machine) + " · " : ""}${online}</dd></dl>
        ${st?.detail?.output_tail ? `<pre class="small">${esc(st.detail.output_tail)}</pre>` : ""}</details></div>
    ${actions ? `<div class="callout-actions">${actions}</div>` : ""}
  </div>`;
}

function filterSummary(m, f) {
  const unit = m.unit ? " " + m.unit : "";
  const hasMin = f.min !== undefined && f.min !== "", hasMax = f.max !== undefined && f.max !== "";
  if (hasMin && hasMax) return `${f.min}–${f.max}${unit}`;
  if (hasMin) return `≥ ${f.min}${unit}`;
  if (hasMax) return `≤ ${f.max}${unit}`;
  if (f.bool && f.bool !== "any") return f.bool === "yes" ? "Yes" : "No";
  if (f.set?.length) return f.set.length === 1 ? f.set[0] : `${f.set.length} selected`;
  if (f.text?.trim()) return `“${f.text.trim()}”`;
  return "";
}

function filtersHtml({ metas, filtered }) {
  const u = ui();
  const d = S.d;
  const usable = metas.filter((m) => m.type !== "url" && m.type !== "image" && (m.distinct.length || m.requested));
  const active = usable.filter((m) => filterActive(u.filters[m.key]));
  // A short list without attributes is quicker to scan than to filter.
  if (!usable.length && d.options.length <= 7 && !u.text.trim()) return "";
  const live = d.options.filter((o) => !o.excluded);
  const fs = usable.map((m) => {
    const f = u.filters[m.key] || {};
    const on = filterActive(f);
    const k = esc(m.key);
    let body;
    if (m.type === "number") {
      body = `<div class="range">
          <label class="lf">Min<input class="field" type="number" step="any" inputmode="decimal" data-filter="${k}" data-part="min" value="${esc(f.min ?? "")}"></label>
          <label class="lf">Max<input class="field" type="number" step="any" inputmode="decimal" data-filter="${k}" data-part="max" value="${esc(f.max ?? "")}"></label></div>
        ${m.min !== null ? `<p class="hint">Options range from ${m.min.toLocaleString()} to ${m.max.toLocaleString()}${m.unit ? " " + esc(m.unit) : ""}.</p>` : ""}`;
    } else if (m.type === "boolean") {
      body = `<div class="choices" role="radiogroup" aria-label="${esc(m.label)}">${["any", "yes", "no"].map((v) => `<label class="choice"><input type="radio" name="bool-${k}" data-filter="${k}" data-part="bool" value="${v}" ${(f.bool || "any") === v ? "checked" : ""}>${v === "any" ? "Any" : v === "yes" ? "Yes" : "No"}</label>`).join("")}</div>`;
    } else if ((m.type === "enum" || m.type === "tags") && m.distinct.length) {
      const count = (v) => live.filter((o) => [].concat(o.attributes[m.key] ?? []).map(String).includes(v)).length;
      body = `<div class="choices">${m.distinct.map((v) => `<label class="choice"><input type="checkbox" data-set="${k}" value="${esc(v)}" ${(f.set || []).includes(v) ? "checked" : ""}>${esc(v)}<span class="ct">${count(v)}</span></label>`).join("")}</div>`;
    } else {
      body = `<label class="lf">Contains<input class="field" type="text" data-filter="${k}" data-part="text" value="${esc(f.text ?? "")}"></label>`;
    }
    return `<details class="fpop ${on ? "on" : ""}" data-pop="${k}" ${S.pop === m.key ? "open" : ""}>
      <summary class="fbtn" title="${esc(m.def.description || `Filter by ${m.label}`)}" aria-haspopup="dialog"><span class="flabel">${esc(m.label)}${on ? `: <span class="val">${esc(filterSummary(m, f))}</span>` : ""}</span>${m.requested ? ` <span class="dot" title="Requested from the agent"></span>` : ""}${icon("chevron-down", 14)}</summary>
      <div class="pop-scrim" data-action="close-pop"></div>
      <div class="pop" role="dialog" aria-label="Filter by ${esc(m.label)}"><div class="pop-title"><span>${esc(m.label)}${m.unit ? ` (${esc(m.unit)})` : ""}</span>${on ? `<button class="btn small ghost" data-action="clear-filter" data-key="${k}">Clear</button>` : ""}<button class="icon-btn" data-action="close-pop" aria-label="Close">${icon("x", 16)}</button></div>${body}
        <button class="btn primary pop-done" data-action="close-pop">Done</button></div>
    </details>`;
  }).join("");
  const chips = [
    u.text.trim() ? `<span class="afchip">Matches “${esc(u.text.trim())}”<button data-action="clear-text" aria-label="Remove search">${icon("x", 13)}</button></span>` : "",
    ...active.map((m) => `<span class="afchip">${esc(m.label)}: ${esc(filterSummary(m, u.filters[m.key]))}<button data-action="clear-filter" data-key="${esc(m.key)}" aria-label="Remove ${esc(m.label)} filter">${icon("x", 13)}</button></span>`),
  ].filter(Boolean);
  return `<div class="toolbar">
      <div class="tsearch">${icon("search", 15)}<input type="search" id="opt-text" placeholder="Search options" aria-label="Search options" value="${esc(u.text)}"><span class="kbd" aria-hidden="true">/</span></div>
      ${fs ? `<div class="filters"><span class="tlabel">${icon("filter", 14)}${active.length ? `${active.length} filter${active.length > 1 ? "s" : ""}` : "Filter"}</span>${fs}</div>` : ""}
      <span class="spacer"></span>
    </div>
    ${chips.length ? `<div class="active-filters" role="status">
      ${chips.join("")}
      <button class="btn small ghost" data-action="clear-all-filters">Reset</button>
      ${active.length ? `<label class="check-label"><input type="checkbox" id="keep-unknown" ${u.keepUnknown ? "checked" : ""}> Keep options with unknown values</label>` : ""}
      <span class="spacer"></span>
      ${filtered.length ? `<button class="btn small" data-action="exclude-filtered" title="Record the ${filtered.length} hidden options as ruled out, with the filter as the reason">${icon("x", 14)}Rule out ${filtered.length} hidden</button>` : ""}
    </div>` : ""}`;
}

function sortState(key) {
  const s = ui().sort;
  return s && s.key === key ? (s.dir === "asc" ? "ascending" : "descending") : "none";
}
function sortHead(key, label, extra = "") {
  const st = sortState(key);
  return `<button class="sortb" data-sort="${esc(key)}" title="Sort by ${esc(label.replace(/<[^>]+>/g, ""))}">${label}${extra}${icon(st === "none" ? "sort" : st === "ascending" ? "arrow-up" : "arrow-down", 13)}</button>`;
}

function bestTitle(m) { return `${m.better === "lower" ? "Lowest" : "Highest"} ${m.label.toLowerCase()} among shown options`; }
const bestTag = (m) => `<span class="best-tag">${m.better === "lower" ? "lowest" : "highest"}</span>`;

function tableHtml({ metas, visible, best }, single) {
  if (!visible.length) return S.d.options.length ? `<div class="panel muted" style="margin-top:12px">No options match the filters. <button class="btn small ghost" data-action="clear-all-filters">Reset filters</button></div>` : "";
  const cols = metas.filter((m) => m.type !== "image");
  return `<div class="table-wrap"><table class="opts${cols.length ? "" : " bare"}">
    <thead><tr><th class="check"><span class="sr-only">Select</span></th><th class="label" aria-sort="${sortState("__label")}">${sortHead("__label", "Option")}</th>
      ${cols.map((m) => `<th class="${m.type === "number" ? "num" : ""}" aria-sort="${sortState(m.key)}" title="${esc([m.def.description, m.requested && "Requested from the agent"].filter(Boolean).join(" · "))}">${sortHead(m.key, esc(m.label),
        (m.requested ? ` <span class="req" aria-label="requested"></span>` : "") + (m.better ? ` <span class="better">${m.better} better</span>` : ""))}</th>`).join("")}
      <th><span class="sr-only">Actions</span></th></tr></thead>
    <tbody>${visible.map((o, i) => `
      <tr class="opt ${S.selection.has(o.id) ? "selected" : ""} ${S.focus === i ? "focus" : ""}" data-option="${esc(o.id)}">
        <td class="check"><span class="pick-hit"><input class="pick" type="${single ? "radio" : "checkbox"}" name="pick" data-pick="${esc(o.id)}" ${S.selection.has(o.id) ? "checked" : ""} aria-label="Select ${esc(o.label)}"></span></td>
        <td class="label">${optImgHtml(o, "thumb")}
          <div class="opt-label">${o.url ? `<a href="${esc(o.url)}" target="_blank" rel="noopener">${esc(o.label)}</a>` : esc(o.label)}${suggestedTag(o)}</div>
          ${o.description ? `<div class="opt-desc">${esc(o.description)}</div>` : ""}</td>
        ${cols.map((m) => {
          const v = o.attributes[m.key];
          const isBest = best[m.key] !== undefined && v === best[m.key];
          const cls = [v == null ? "missing" : "", typeof v === "number" || m.type === "number" ? "num" : "", isBest ? "best" : ""].join(" ");
          return `<td class="${cls}" ${isBest ? `title="${esc(bestTitle(m))}"` : ""}>${isBest ? bestTag(m) : ""}${cellHtml(v, m, o.attribute_meta[m.key], asked(o, m.key))}</td>`;
        }).join("")}
        <td class="act">${optMenuHtml(o, false)}</td>
      </tr>`).join("")}</tbody></table></div>`;
}

function cardsHtml({ metas, visible, best }, single) {
  if (!visible.length) return S.d.options.length ? `<div class="panel muted" style="margin-top:12px">No options match the filters. <button class="btn small ghost" data-action="clear-all-filters">Reset filters</button></div>` : "";
  const cols = metas.filter((m) => m.type !== "image");
  return `<div class="cards">${visible.map((o, i) => `
    <div class="card ${S.selection.has(o.id) ? "selected" : ""} ${S.focus === i ? "focus" : ""}" data-option="${esc(o.id)}">
      ${optImgHtml(o, "hero")}
      <div class="body">
        <div class="top"><span class="pick-hit"><input class="pick" type="${single ? "radio" : "checkbox"}" name="pick" data-pick="${esc(o.id)}" ${S.selection.has(o.id) ? "checked" : ""} aria-label="Select ${esc(o.label)}"></span>
          <div class="opt-label">${o.url ? `<a href="${esc(o.url)}" target="_blank" rel="noopener">${esc(o.label)}</a>` : esc(o.label)}${suggestedTag(o)}</div>
          ${optMenuHtml(o, true)}</div>
        ${o.description ? `<div class="opt-desc">${esc(o.description)}</div>` : ""}
        ${cols.length ? `<dl>${cols.map((m) => {
          const v = o.attributes[m.key];
          const isBest = best[m.key] !== undefined && v === best[m.key];
          return `<dt>${esc(m.label)}</dt><dd class="${v == null ? "missing" : ""} ${isBest ? "best" : ""}" ${isBest ? `title="${esc(bestTitle(m))}"` : ""}>${isBest ? bestTag(m) : ""}${cellHtml(v, m, o.attribute_meta[m.key], asked(o, m.key))}</dd>`;
        }).join("")}</dl>` : ""}
      </div>
    </div>`).join("")}</div>`;
}

function suggestedTag(o) {
  if (!o.suggested_by) return "";
  const yours = o.suggested_by === (S.config?.owner || "me");
  return ` <span class="suggested" title="${esc(`Added by ${o.suggested_by} ${ago(o.suggested_at)}`)}">${yours ? "yours" : `from ${esc(o.suggested_by)}`}</span>`;
}

// None of the options fit: add your own. The requester is asked to fill in its attributes; its cells show
// that they're on the way, and it can be picked right away.
function suggestHtml(d) {
  return `<button class="suggest-btn" data-action="suggest">${icon("plus", 15)}${d.options.length ? "None of these? Add your own option" : "Add an option"}</button>`;
}

// You write the option the way the requester writes theirs: for whoever decides, not as a message to the
// requester. An unsent draft survives closing the dialog.
async function suggestOption() {
  const d = S.d, who = d.source || "the requester";
  const draft = S.optionDrafts[d.id] || {};
  const o = await ask({ title: "Add your own option",
    body: `<p>Write it as you would put it to whoever decides. It's shown next to the other options. ${attrKeys(d).length ? `${esc(who)} is asked to fill in its attributes` : `If you give it no description, ${esc(who)} is asked to write one`}, and you can pick it right away.</p>`,
    fields: [
      { name: "label", label: "Option", value: draft.label, placeholder: "A short name for it", required: true },
      { name: "description", label: "Description (optional)", value: draft.description, placeholder: "What it is and why it's worth considering", multiline: true },
      { name: "url", label: "Link (optional)", value: draft.url, placeholder: "https://…", type: "url" },
    ], onDraft: (v) => (S.optionDrafts[d.id] = v), ok: "Add option" });
  if (!o?.label) return;
  const option = { label: o.label, description: o.description, url: o.url || null, suggested: true };
  if (await act(() => api("POST", `/api/decisions/${d.id}/options`, option), `Added “${o.label}”${attrKeys(d).length ? `, asked ${who} to fill it in` : o.description ? "" : `, asked ${who} to describe it`}`)) delete S.optionDrafts[d.id];
}

// "Rule out" offers both the quick action and one with a reason, so neither depends on a hidden modifier.
function optMenuHtml(o, compact) {
  return `<details class="omenu ruleout" data-menu="${esc(o.id)}">
    <summary class="omenu-btn ${compact ? "icon-only" : ""}" aria-label="${compact ? `Actions for ${esc(o.label)}` : `Rule out ${esc(o.label)}`}" title="${compact ? "Actions" : "Rule out"}">${compact ? icon("more", 16) : `${icon("x", 14)}Rule out${icon("chevron-down", 14)}`}</summary>
    <div class="menu">
      <button data-action="exclude" data-id="${esc(o.id)}">${icon("x", 15)}Rule out<span class="kbd">X</span></button>
      <button data-action="add-reason" data-id="${esc(o.id)}">${icon("pencil", 15)}Rule out with reason…</button>
      ${o.url ? `<a href="${esc(o.url)}" target="_blank" rel="noopener">${icon("external", 15)}Open link</a>` : ""}
    </div></details>`;
}

function miniHtml(o, kind) {
  return `<div class="mini-opt ${kind}"><span class="opt-label">${esc(o.label)}</span>
    <span class="why">${kind === "excluded" ? esc(o.exclude_reason || "") : ""}</span>
    ${kind === "excluded" && !o.exclude_reason ? `<button class="btn small ghost" data-action="add-reason" data-id="${esc(o.id)}">${icon("pencil", 14)}Add reason</button>` : ""}
    ${kind === "excluded" ? `<button class="btn small ghost" data-action="include" data-id="${esc(o.id)}">${icon("undo", 14)}Restore</button>`
                          : `<button class="btn small ghost" data-action="exclude" data-id="${esc(o.id)}">${icon("x", 14)}Rule out</button>`}</div>`;
}

function decideBarHtml(d, single, { visible }) {
  if (isWaiting(d)) return `<div class="decide-bar locked" role="region" aria-label="Decide">
    <div class="sel">${icon("lock", 15)}<span>Locked until ${d.waiting_on.map((id) => `<a href="/d/${esc(id)}" data-nav>${esc(id)}</a>`).join(" and ")} ${d.waiting_on.length > 1 ? "are" : "is"} decided</span></div></div>`;
  const n = S.selection.size;
  const min = d.min_select, max = d.max_select;
  const valid = n >= min && (max === null || n <= max);
  const chosen = d.options.filter((o) => S.selection.has(o.id));
  const labels = chosen.map((o) => o.label);
  const hidden = chosen.filter((o) => !visible.includes(o));
  const { need } = pickWords(min, max);
  // Say which limit applies before the button refuses.
  const limit = single ? "" : n < min ? `${min - n} more needed` : max !== null ? (n >= max ? "limit reached" : `up to ${max}`) : "";
  const why = valid ? "" : n < min ? (min === 1 ? "Select an option first" : `Select at least ${min} options`) : `Select at most ${max} options`;
  const sel = !n ? `<span class="need">${need}</span>`
    : !valid && n > (max ?? Infinity) ? `<span class="need warn">${why}</span>`
    : single ? `<span class="names" title="${esc(labels[0])}">${esc(labels[0])}</span>`
    : `<span class="count">${n} selected</span>${limit ? `<span class="limit">· ${limit}</span>` : ""}<span class="names" title="${esc(labels.join(", "))}">${esc(labels.join(", "))}</span>`;
  const note = S.notes[d.id] || "";
  return `<div class="decide-bar ${note ? "with-reason" : ""}" role="region" aria-label="Decide">
    <div class="sel" aria-live="polite">${sel}</div>
    ${hidden.length ? `<div class="hid" role="status" title="${esc(hidden.map((o) => o.label).join(", "))}">${icon("help", 14)}<span>${hidden.length} selected outside results</span>
      <button class="btn small ghost" data-action="clear-all-filters">Show</button><button class="btn small ghost" data-action="deselect-hidden">Deselect</button></div>` : ""}
    <button class="reason-field" data-action="edit-reason" title="${note ? "Edit the reason" : "Write a reason"}"><span class="rl">Reason</span><span class="rv ${note ? "" : "empty"}">${esc(note || `Optional, shown to ${d.source || "the requester"}`)}</span></button>
    <button class="btn ghost small add-reason-btn" data-action="edit-reason">${icon("pencil", 14)}Reason</button>
    <button class="btn primary" data-action="resolve" ${valid && !S.resolving ? "" : "disabled"} title="${esc(why || "Decide (⌘↵)")}" aria-keyshortcuts="Meta+Enter Control+Enter">${S.resolving ? "Deciding…" : `${icon("check", 15)}Decide`}<span class="kbd" aria-hidden="true">⌘↵</span></button>
    ${effectsNote(d)}
    ${S.resolveError?.id === d.id ? `<div class="bar-note bad" role="alert">${icon("ban", 15)}<span>Couldn't decide: ${esc(S.resolveError.message)}</span>
      <button class="btn small" data-action="resolve" ${valid ? "" : "disabled"}>Retry</button></div>` : ""}
  </div>
  <div class="kbd-hint" aria-hidden="true"><span><span class="kbd">J</span><span class="kbd">K</span> move</span><span><span class="kbd">Space</span> select</span><span><span class="kbd">X</span> rule out</span>${attrKeys(d).length || d.options.length > 7 ? `<span><span class="kbd">/</span> search</span>` : ""}<span><span class="kbd">⌘</span><span class="kbd">↵</span> decide</span></div>`;
}

function attrRequestHtml(d, metas) {
  const requested = metas.filter((m) => m.requested);
  const active = d.options.filter((o) => !o.excluded);
  return `<div class="block-head"><h2>Ask for attributes</h2></div>
    <p class="section-note">Missing something to compare on? ${esc(d.source || "The requester")} is notified and fills values in, best effort.</p>
    <form class="form-row" id="attr-form">
      <label class="lf key">Key<input class="input" name="key" autocapitalize="none" autocorrect="off" spellcheck="false" placeholder="delivery_days" required></label>
      <label class="lf grow">What you want to know<input class="input" name="description" placeholder="Days until it arrives"></label>
      <button class="btn">Ask</button>
    </form>
    ${requested.length ? `<div class="req-list">${requested.map((m) => {
      const have = active.filter((o) => o.attributes[m.key] != null).length;
      const pct = active.length ? Math.round((have / active.length) * 100) : 0;
      return `<div class="req-item"><span class="k">${esc(m.label)}</span><span class="d">${esc(m.def.description || "")}</span>
        <span class="muted small" title="${have} of ${active.length} options have a value">${have}/${active.length}</span><span class="progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100" aria-label="${esc(m.label)} filled in"><i style="width:${pct}%"></i></span>
        <button class="icon-btn" data-action="cancel-attr" data-key="${esc(m.key)}" title="Withdraw request" aria-label="Withdraw request for ${esc(m.label)}">${icon("x", 14)}</button></div>`;
    }).join("")}</div>` : ""}`;
}

function listenersHtml(d) {
  const rows = S.deliveries.slice(0, 12).map((x) => `<tr>
      <td>${esc(x.event_type)}<div class="muted small">${ago(x.created_at)}</div></td>
      <td data-th="Status"><span class="badge ${x.status}">${x.status}</span>${x.require_ack && !x.acked_at && x.status === "delivered" ? `<div class="muted small">awaiting ack</div>` : ""}</td>
      <td data-th="Attempts" class="small">${x.total_attempts}× ${x.last_status ? `· ${x.last_status}` : ""}${x.last_error && !x.last_status ? `<div class="muted" title="${esc(x.last_error)}">${esc(x.last_error.slice(0, 40))}</div>` : ""}
        ${x.next_attempt_at ? `<div class="muted">next ${new Date(x.next_attempt_at).toLocaleTimeString()}</div>` : ""}</td>
      <td style="text-align:right"><button class="btn small ghost" data-action="redeliver" data-id="${x.id}" title="Fire again now">Re-fire</button></td></tr>`).join("");
  const ls = S.listeners || [];
  if (!ls.length && !rows && d.status !== "open") return "";
  // Not telling a listener only makes sense for one that would hear you decide.
  const eyes = d.status === "open" && ls.some((l) => l.silenceable);
  return `<div class="block-head"><h2>Who hears what</h2><span class="count">${ls.length || ""}</span></div>
    ${ls.length ? `${eyes ? `<p class="section-note">Use the eye to decide without telling one, e.g. when fixing a typo.</p>` : ""}${ls.map((l) => listenerHtml(l, d.id, eyes)).join("")}`
                : `<p class="section-note">Nobody is listening right now. The decision is still recorded, and the requester can check it later.</p>`}
    ${rows ? `<div class="deliveries"><h3>Webhook deliveries</h3><div class="table-scroll stack"><table class="plain"><tr><th>Event</th><th>Status</th><th>Attempts</th><th><span class="sr-only">Actions</span></th></tr>${rows}</table></div></div>` : ""}`;
}

// The events a listener hears, in the user's words. Any other is shown by its type.
const HEARD = {
  "*": "Everything", "decision.*": "Everything about it", "goal.*": "Everything about the goal", "proof.*": "Everything about the proof",
  "decision.resolved": "Decided", "decision.expired": "Expired", "decision.cancelled": "Cancelled", "decision.reopened": "Reopened",
  "decision.told": "Your comment", "goal.told": "Your comment", "options.suggested": "Your own option", "attributes.requested": "Attribute you ask for",
  "dependency.edited": "Edit to what it depends on", "proof.agreed": "Proof agreed to", "proof.passed": "Proof passed", "proof.failed": "Proof failed",
  "permissions.allowed": "What you allow it", "permissions.declined": "What you decline",
  "goal.reactivated": "Reactivated", "proof.removed": "Proof removed", "goal.achieved": "Achieved", "goal.abandoned": "Abandoned", "goal.retired": "Retired", "standard.breached": "Breached", "standard.notice": "Notice",
  "standard.paused": "Paused", "standard.pause_declined": "Pause declined", "standard.unpaused": "Pause over",
};
const heardHtml = (events) => `<div class="hears">${events.map((e) => `<span class="ev-chip" title="${esc(e)}">${esc(HEARD[e] || e)}</span>`).join("")}</div>`;

// Who one listener is, and how it's reached: {name, sub, live}, as HTML.
function listenerParts(l, subject) {
  const short = l.session_id ? ` <code>${esc(l.session_id.slice(0, 8))}</code>` : "";
  if (l.kind === "webhook") return { live: "on hook", name: l.scope === "global" ? "Global webhook" : "Webhook",
    sub: `<span class="mono">${esc(l.url)}</span>${l.require_ack ? " · re-fires until acked" : ""}` };
  if (l.kind === "long-poll") return { live: l.connected ? "on" : "", name: l.session_id ? sessionLink(l, `${esc(l.actor)}${short}`) : esc(l.actor),
    sub: `waiting live since ${ago(l.since)}` };
  const left = (l.left || []).filter((id) => id !== subject);
  const how = { requester: "asked this", steward: "the goal's steward", start: "started new each time",
    wait: `${esc(l.id)}, resumed once ${left.length ? `${subjectLinks(left)} ${left.length > 1 ? "are" : "is"} settled too` : "this is settled"}` }[l.kind];
  return { live: l.online ? "on" : "off", name: l.kind === "start" ? `A new ${esc(l.agent)} session` : sessionLink(l, `${esc(l.agent)}${short}`),
    sub: `${how} · ${esc(l.machine)}${l.online ? "" : ", whose resumer is offline: it hears once that's back"}` };
}
const heldHtml = (l) => l.held ? `<div class="l-held">Hears with ${esc(l.held.wait)} instead: ${l.held.events.map((e) => esc(HEARD[e] || e)).join(", ")}</div>` : "";

function listenerHtml(l, subject, eyes) {
  const x = listenerParts(l, subject), eye = eyes && l.silenceable, off = eye && S.silenced.has(l.id);
  const who = esc(l.actor || (l.kind === "webhook" ? "the webhook" : l.agent));
  return `<div class="listener ${off ? "silenced" : ""}"><span class="live ${x.live}"></span>
    <div class="l-body"><strong>${x.name}</strong><div class="l-sub">${x.sub}</div>${heardHtml(l.events)}${heldHtml(l)}</div>
    ${eye ? `<button class="icon-btn eye ${off ? "off" : ""}" data-action="toggle-silence" data-id="${esc(l.id)}" aria-pressed="${off}"
      aria-label="${off ? `Notify ${who} when you decide` : `Don't notify ${who} when you decide`}"
      title="${off ? "Won't be notified when you decide. Click to notify." : "Will be notified when you decide. Click to skip it."}">${off ? EYE_OFF : EYE}</button>` : ""}</div>`;
}

function goalListenersHtml(g) {
  const ls = S.goalListeners || [];
  if (!ls.length) return "";
  return `<div class="block-head"><h2>Who hears what</h2><span class="count">${ls.length}</span></div>${ls.map((l) => listenerHtml(l, g.id)).join("")}`;
}

const EYE = icon("eye", 15);
const EYE_OFF = icon("eye-off", 15);

const EVENT_ICONS = {
  "decision.created": "sparkle", "decision.updated": "pencil", "decision.resolved": "check", "decision.reopened": "rotate",
  "decision.cancelled": "ban", "decision.expired": "clock", "decision.reminded": "flag", "decision.commented": "message", "decision.told": "send", "options.added": "plus", "options.suggested": "plus", "options.updated": "pencil",
  "option.removed": "minus", "options.excluded": "x", "options.included": "undo", "attributes.requested": "help",
  "attributes.request_cancelled": "ban", "webhook.acked": "check", "webhook.redelivered": "send", "webhook.created": "webhook", "webhook.updated": "webhook", "webhook.deleted": "webhook",
  "permissions.asked": "key", "permissions.allowed": "check", "permissions.declined": "ban", "permissions.lapsed": "clock",
  "decision.unblocked": "unlock", "dependency.changed": "link", "dependency.edited": "link", "resume.started": "play", "resume.queued": "clock", "resume.finished": "check", "resume.failed": "ban", "resume.skipped": "play", "resume.manual": "check", "resume.waiting": "clock", "resume.requested": "play",
};
const EVENT_TONE = { "decision.resolved": "resolved", "decision.expired": "bad", "resume.failed": "bad" };

function eventText(e, d = S.d) {
  const label = (id) => d?.options.find((o) => o.id === id)?.label || id;
  const x = e.data;
  const quote = (t) => `<div class="sub">“${esc(t)}”</div>`;
  switch (e.type) {
    case "decision.created": return `created this decision with ${x.decision.options.length} option${x.decision.options.length === 1 ? "" : "s"}`;
    case "decision.updated": {
      const due = x.changes.due_at?.[1];
      const rest = Object.keys(x.changes).filter((k) => !["due_at", "due_reason", "priority"].includes(k));
      const priority = x.changes.priority?.[1], why = x.changes.due_reason?.[1];
      const deps = x.changes.depends_on && x.changes.depends_on[1].map((y) => y.decision);
      const [was, now] = x.changes.goals || [[], []];
      const linked = now.filter((g) => !was.includes(g)), unlinked = was.filter((g) => !now.includes(g));
      const other = [...new Set(rest.filter((k) => !["depends_on", "goals", "issues"].includes(k))
        .map((k) => ["min_select", "max_select"].includes(k) ? "pick rule" : k))];
      return [priority ? `made it <strong>${esc(priority)} priority</strong>${x.changes.due_at && !due ? ", so it no longer expires" : ""}` : "",
              due ? `moved the deadline to <strong title="${esc(fullTime(due))}">${esc(whenTime(due))}</strong>${why ? ` (${esc(why)})` : ""}` : why ? `gave a reason for the deadline: ${esc(why)}` : "",
              deps ? (deps.length ? `made it depend on <strong>${esc(deps.join(", "))}</strong>` : "removed its dependencies") : "",
              linked.length ? `linked it to <strong>${esc(linked.map(goalLabel).join(", "))}</strong>` : "",
              unlinked.length ? `unlinked it from <strong>${esc(unlinked.join(", "))}</strong>` : "",
              issueChangeText(x.changes.issues),
              other.length ? `edited the ${esc(other.join(", "))}` : ""].filter(Boolean).join(" and ");
    }
    case "decision.resolved": return `${x.previous_status !== "resolved" ? "decided" : String(x.previous_resolution?.selected) === String(x.resolution.selected) ? "confirmed" : "changed the decision to"} <strong>${esc(x.resolution.selected.map(label).join(", "))}</strong>${x.resolution.note ? quote(x.resolution.note) : ""}${x.resolution.filters ? `<div class="sub">Filters: ${esc(x.resolution.filters)}</div>` : ""}${x.silenced ? `<div class="sub">Didn't notify ${esc(x.silenced.join(", "))}</div>` : ""}`;
    case "decision.reopened": return `reopened it${x.due_at ? ` with a new deadline, <span title="${esc(fullTime(x.due_at))}">${esc(whenTime(x.due_at))}</span>` : ""}${x.note ? quote(x.note) : ""}`;
    case "decision.expired": return `expired it: nobody decided before the deadline${x.due_reason ? ` (${esc(x.due_reason)})` : ""}${x.fallback?.option && !x.fallback.excluded ? `, so it falls back on <strong>${esc(x.fallback.label)}</strong>` : ""}`;
    case "decision.reminded": return `reminded you: it's high priority and still undecided`;
    case "decision.unblocked": return `unlocked it${x.after ? `: <strong>${esc(x.after)}</strong> is settled` : ""}${x.due_at ? `, so its deadline starts: <span title="${esc(fullTime(x.due_at))}">${esc(whenTime(x.due_at))}</span>` : ""}`;
    case "dependency.changed": return `noted that <strong>${esc(x.decision)}</strong> ${x.status === "open" ? "was reopened" : x.status === "resolved" ? "was decided" : `was ${esc(x.status)}`}`;
    case "dependency.edited": return `noted that <strong>${esc(x.decision)}</strong>, which this depends on, was edited by ${esc(x.by)}${x.session ? " (from this decision's own session)" : ""}<pre class="diff">${x.diff.map((l) => `<span class="${/^\s*\+/.test(l) ? "add" : /^\s*-/.test(l) ? "del" : ""}">${esc(l)}</span>`).join("")}</pre>`;
    case "decision.cancelled": return `cancelled it${x.note ? quote(x.note) : ""}`;
    case "decision.commented": return `commented<div class="comment">${esc(x.text)}</div>`;
    case "decision.told": return `commented, for the agent<div class="comment">${esc(x.text)}</div>`;
    case "options.added": return `added ${x.options.map((o) => `<strong>${esc(o.label)}</strong>`).join(", ")}`;
    case "options.suggested": return `suggested ${x.options.map((o) => `<strong>${esc(o.label)}</strong>`).join(", ")} and asked for its details`;
    case "options.updated": {
      const ids = Object.keys(x.options);
      const attrs = [...new Set(ids.flatMap((id) => Object.keys(x.options[id].attributes || {})))];
      return `updated ${ids.length} option${ids.length > 1 ? "s" : ""}${attrs.length ? ` (${esc(attrs.join(", "))})` : ""}`;
    }
    case "option.removed": return `removed <strong>${esc(x.option.label)}</strong>`;
    case "options.excluded": return `ruled out <strong>${esc(x.option_ids.map(label).join(", "))}</strong>${x.reason ? quote(x.reason) : ""}`;
    case "options.included": return `restored <strong>${esc(x.option_ids.map(label).join(", "))}</strong>`;
    case "attributes.requested": return `asked for ${Object.entries(x.attributes).map(([k, v]) => `<strong>${esc(k)}</strong>${v.description ? ` (${esc(v.description)})` : ""}`).join(", ")}`;
    case "attributes.request_cancelled": return `withdrew the request for <strong>${esc(x.key)}</strong>`;
    case "resume.started": return heardAtWork(x, "the agent session") || (x.window ? `woke the agent session in ${esc(x.window.client)}` : "started resuming the agent session");
    case "resume.queued": return "queued the message in the open Codex thread";
    case "resume.finished": return "resumed the agent session";
    case "resume.failed": return `couldn't resume the agent session${x.error || x.exit_code != null ? quote(x.error || `exit ${x.exit_code}`) : ""}`;
    case "resume.skipped": return `left it to the live session to hear${x.reason ? quote(x.reason) : ""}`;
    case "resume.waiting": return `${x.told ? "passed it on to the agent session's run" : "held off resuming the agent session"}${x.reason ? quote(x.reason) : ""}`;
    case "resume.manual": return "resumed the agent session by hand";
    case "resume.requested": return `asked for the agent session to be resumed again${x.note ? quote(x.note) : ""}`;
    case "permissions.asked": case "permissions.allowed": case "permissions.declined": case "permissions.lapsed": return permissionText(e);
    case "webhook.acked": return `acknowledged a webhook delivery`;
    case "webhook.redelivered": return `re-fired a webhook delivery`;
    case "webhook.created": return `added a webhook to <span class="mono">${esc(x.webhook.url)}</span>`;
    case "webhook.updated": return x.changes.active === 0 ? "paused a webhook" : x.changes.active === 1 ? "resumed a webhook" : `edited a webhook's ${esc(Object.keys(x.changes).join(", "))}`;
    case "webhook.deleted": return `removed the webhook to <span class="mono">${esc(x.webhook.url)}</span>`;
    default: return esc(e.type);
  }
}

// A comment on the decision or goal as a whole. Enter sends it to the agent: it's resumed with it, or a live wait
// hears it. "Comment only" keeps it on this page, and nobody is told.
function composerHtml(what, note = "") {
  return `<form class="composer" id="comment-form"><label class="sr-only" for="comment">Comment on the ${what}</label>
    <input id="comment" class="input" name="text" placeholder="Comment on the ${what} as a whole: less text, a visual, another approach…" autocomplete="off">
    <button class="btn primary" title="The agent hears it: its session is resumed with it, or a live wait wakes up">${icon("send", 14)}Send to agent</button>
    <button class="btn ghost" name="quiet" value="1" title="Keep it on this page: nobody is told">Comment only</button></form>${note}`;
}

function activityHtml(d) {
  const evs = [...S.events].reverse();
  return `<div class="block-head"><h2>Activity</h2><span class="count" title="Append-only, SHA-256 hash-chained">${S.events.length} event${S.events.length === 1 ? "" : "s"} · tamper-evident</span></div>
    ${composerHtml("decision", d.resume ? "" : `<p class="section-note">No agent session is recorded on this decision, so only an agent waiting on it live (or a webhook) hears what you send now.</p>`)}
    <ul class="timeline">${evs.map((e) => `<li>
      <span class="ic ${EVENT_TONE[e.type] || ""}">${icon(EVENT_ICONS[e.type] || "sparkle", 14)}</span>
      <div class="ev"><span class="who">${esc(e.actor)}</span> <span class="what">${eventText(e)}</span><span class="when" title="${esc(fullTime(e.ts))}">${ago(e.ts)}</span>
        <details><summary>Technical details</summary><div class="tech">#${e.seq} · ${esc(e.type)} · hash ${esc(e.hash.slice(0, 16))}…</div><pre>${esc(JSON.stringify(e.data, null, 2))}</pre></details></div>
    </li>`).join("")}</ul>`;
}

// ------------------------------------------------------------------ goals and the map

const GOAL_STATUS = { active: "Active", achieved: "Achieved", abandoned: "Abandoned", retired: "Retired" };
// A standard's condition: what to call it, its icon, and its tone.
const CONDITION = { unchecked: ["Unchecked", "help", "waiting"], holding: ["Holding", "check-circle", "ok"], notice: ["Notice", "eye", "warn"], breached: ["Breached", "ban", "bad"], paused: ["Paused", "clock", "waiting"] };
// What to show a standard as: a paused one isn't checked, so it never shows as what its last check found.
const condOf = (g) => g.condition && g.status === "active" && (g.paused || g.standard?.paused) ? "paused" : g.condition;
const whenWords = (iso) => new Date(iso).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
// An active standard is colored by its condition, and drawn with a shield: it's kept, not achieved.
const goalIcon = (g, size = 14) => {
  const cond = g.condition && g.status === "active" ? ` cond-${esc(condOf(g))}` : "";
  const what = g.condition ? `${GOAL_STATUS[g.status] || g.status} standard${cond ? `, ${CONDITION[condOf(g)][0].toLowerCase()}` : ""}` : `${GOAL_STATUS[g.status] || g.status} goal`;
  return `<span class="gi ${esc(g.status)}${cond}" aria-label="${esc(what)}">${icon(g.condition ? "shield" : "target", size)}</span>`;
};
const everyWords = (s) => { for (const [u, n] of [["week", 604800], ["day", 86400], ["hour", 3600], ["minute", 60]]) if (s % n === 0) return s === n ? `every ${u}` : `every ${s / n} ${u}s`; return `every ${s} seconds`; };
const goalsIn = (space) => S.goals.filter((g) => g.space === space);
const goalLabel = (id) => { const g = S.goals.find((x) => x.id === id); return g ? `${g.id} · ${g.title}` : id; };

// Goals a goal leads up to through what it serves, so nothing can be made to serve its own subgoal.
function goalAncestors(id, seen = new Set()) {
  for (const up of S.goals.find((g) => g.id === id)?.serves || []) if (!seen.has(up)) { seen.add(up); goalAncestors(up, seen); }
  return seen;
}
function goalDescendants(id) {
  const out = new Set();
  const walk = (x) => S.goals.filter((g) => g.serves.includes(x)).forEach((g) => { if (!out.has(g.id)) { out.add(g.id); walk(g.id); } });
  walk(id);
  return out;
}

// What a goal-picking dialog offers: active goals in the space, minus those that would make no sense.
async function pickGoal({ title, body, space, exclude = new Set(), ok }) {
  const choices = goalsIn(space).filter((g) => g.status === "active" && !exclude.has(g.id))
    .map((g) => ({ value: g.id, label: `${g.id} · ${g.title}` }));
  if (!choices.length) { toast("No goal to pick: create one on the Map first", { info: true }); return null; }
  return ask({ title, body, field: "Goal", choices, ok });
}

// A decision that only points at goals is a row in its goals' cards rather than a card of its own, so a goal with
// sixty decisions toward it is still one card wide. A decision that depends on, or is depended on by, another keeps
// its card, since how they hang together is what the map is for; so does one with no goal on the map.
function mapTrays(g) {
  const byId = new Map(g.nodes.map((n) => [n.id, n]));
  const edges = g.edges.filter((e) => byId.has(e.from) && byId.has(e.to));
  const linked = new Set(edges.filter((e) => e.kind === "depends_on").flatMap((e) => [e.from, e.to]));
  const rowed = new Set(edges.filter((e) => e.kind === "toward" && !linked.has(e.from)).map((e) => e.from));
  const trays = new Map();
  for (const e of edges) if (e.kind === "toward" && rowed.has(e.from)) (trays.get(e.to) || trays.set(e.to, []).get(e.to)).push(byId.get(e.from));
  // Open ones first, then newest first.
  trays.forEach((t) => t.sort((a, b) => (a.status !== "open") - (b.status !== "open") || num(b.id) - num(a.id)));
  return { nodes: g.nodes.filter((n) => !rowed.has(n.id)), edges: edges.filter((e) => !rowed.has(e.from)), trays };
}

// What a goal's tray shows: the first few open decisions, then one line for the settled ones, each unfolded on a
// click (S.mapUnfolded) or to show the decision the map is focused on.
const TRAY = { shown: 5, row: 22, gap: 6, frame: 8 };
function trayItems(id, list, focus, unfolded = S.mapUnfolded) {
  const open = list.filter((d) => d.status === "open"), settled = list.filter((d) => d.status !== "open");
  const holds = (ds) => ds.some((d) => d.id === focus);
  const items = [];
  const fewer = open.length > TRAY.shown + 1;  // never hide just one
  const allOpen = !fewer || unfolded.has(`${id}:open`) || holds(open.slice(TRAY.shown));
  items.push(...(allOpen ? open : open.slice(0, TRAY.shown)).map((d) => ({ d })));
  if (fewer) items.push({ fold: `${id}:open`, open: allOpen, text: allOpen ? "Show fewer" : `+ ${open.length - TRAY.shown} more open` });
  if (settled.length) {
    const all = unfolded.has(`${id}:settled`) || holds(settled);
    const decided = settled.filter((d) => d.status === "resolved").length;
    items.push({ fold: `${id}:settled`, open: all, settled: true, title: settledText(settled),
      text: `${settled.length} settled${decided ? ` · ${decided} decided` : ""}` });
    if (all) items.push(...settled.map((d) => ({ d })));
  }
  return items;
}
const trayHeight = (items) => items.length ? TRAY.gap + TRAY.frame + items.length * TRAY.row : 0;

// "60 settled · 10 decided · 26 expired · 24 cancelled"
function settledText(ds) {
  const n = (st) => ds.filter((d) => d.status === st).length;
  return [`${ds.length} settled`, ...[["resolved", "decided"], ["expired", "expired"], ["cancelled", "cancelled"]]
    .filter(([st]) => n(st)).map(([st, word]) => `${n(st)} ${word}`)].join(" · ");
}

// What something is for sits above it: a goal below the goals it serves, a decision below its goals and the decisions
// it depends on, each just below the lowest card it hangs from (a card grows with its tray). Decisions without either
// start below every goal. Across, each card is drawn under one of those (the lowest), as a tree: a goal's subgoals
// and linked decisions sit together under it, and it's centred over them, so one tree never interleaves with another.
// Cards that hang from nothing and have nothing under them are laid out in rows of their own below the trees.
const MAP = { w: 260, h: 84, gx: 20, gy: 56, pad: 20, tree: 60 };

function layoutMap(g, heightOf = () => MAP.h) {
  const nodes = new Map(g.nodes.map((n) => [n.id, { ...n, ups: [], downs: [] }]));
  const edges = g.edges.filter((e) => nodes.has(e.from) && nodes.has(e.to));
  for (const e of edges) { nodes.get(e.from).ups.push(e.to); nodes.get(e.to).downs.push(e.from); }
  const all = [...nodes.values()].sort((a, b) => (a.kind === b.kind ? 0 : a.kind === "goal" ? -1 : 1) || num(a.id) - num(b.id));
  const h = new Map(all.map((n) => [n.id, heightOf(n)]));
  const y = new Map(), parent = new Map();
  let floor = MAP.pad;
  const yOf = (id) => {
    if (!y.has(id)) {
      const n = nodes.get(id);
      y.set(id, MAP.pad);  // guards against a cycle, which the server refuses anyway
      let lowest = -Infinity;
      for (const up of n.ups) {
        const below = yOf(up) + h.get(up) + MAP.gy;
        if (below > lowest) { lowest = below; parent.set(id, up); }
      }
      y.set(id, Math.max(n.kind === "goal" ? MAP.pad : floor, lowest));
    }
    return y.get(id);
  };
  const goals = all.filter((n) => n.kind === "goal");
  goals.forEach((n) => yOf(n.id));
  floor = Math.max(MAP.pad - MAP.gy, ...goals.map((n) => y.get(n.id) + h.get(n.id))) + MAP.gy;
  all.forEach((n) => yOf(n.id));

  const kids = new Map(all.map((n) => [n.id, []]));
  for (const n of all) if (parent.has(n.id)) kids.get(parent.get(n.id)).push(n);
  const roots = all.filter((n) => !parent.has(n.id));
  const lone = roots.filter((n) => n.kind !== "goal" && !kids.get(n.id).length);
  const trees = roots.filter((n) => !lone.includes(n));
  // Trees first, then goals on their own.
  trees.sort((a, b) => !kids.get(a.id).length - !kids.get(b.id).length);

  const step = MAP.w + MAP.gx;
  const width = new Map();
  const widthOf = (n) => {
    const ks = kids.get(n.id);
    const w = Math.max(MAP.w, ks.reduce((s, k) => s + widthOf(k), 0) + MAP.gx * (ks.length - 1));
    width.set(n.id, w);
    return w;
  };
  const x = new Map();
  const place = (n, left) => {
    const ks = kids.get(n.id);
    if (!ks.length) return x.set(n.id, left + (width.get(n.id) - MAP.w) / 2);
    let at = left + (width.get(n.id) - (ks.reduce((s, k) => s + width.get(k.id), 0) + MAP.gx * (ks.length - 1))) / 2;
    for (const k of ks) { place(k, at); at += width.get(k.id) + MAP.gx; }
    x.set(n.id, (x.get(ks[0].id) + x.get(ks.at(-1).id)) / 2);
  };
  let left = MAP.pad;
  trees.forEach((n, i) => {
    if (i) left += kids.get(n.id).length || kids.get(trees[i - 1].id).length ? MAP.tree : MAP.gx;
    widthOf(n);
    place(n, left);
    left += width.get(n.id);
  });
  if (lone.length) {
    const cols = Math.max(4, Math.floor((left - MAP.pad + MAP.gx) / step), Math.ceil(Math.sqrt(lone.length)));
    let top = Math.max(floor, ...all.filter((n) => !lone.includes(n)).map((n) => y.get(n.id) + h.get(n.id) + MAP.gy));
    for (let i = 0; i < lone.length; i += cols) {
      const row = lone.slice(i, i + cols);
      row.forEach((n, j) => { x.set(n.id, MAP.pad + j * step); y.set(n.id, top); });
      top += Math.max(...row.map((n) => h.get(n.id))) + MAP.gy;
    }
  }
  const at = new Map(all.map((n) => [n.id, { x: x.get(n.id), y: y.get(n.id), h: h.get(n.id) }]));
  return {
    nodes: all, edges, at,
    width: Math.max(...[...at.values()].map((p) => p.x)) + MAP.w + MAP.pad,
    height: Math.max(...[...at.values()].map((p) => p.y + p.h)) + MAP.pad,
  };
}
const num = (id) => Number(String(id).replace(/\D/g, ""));
// How a decision on the map or a goal's page came out, or what it waits for.
const outcomeWords = (d) => d.status === "resolved" ? `→ ${d.outcome.join(", ") || "nothing"}`
  : isWaiting(d) ? `after ${d.waiting_on.join(", ")}` : d.status === "open" ? "Undecided"
  : d.status[0].toUpperCase() + d.status.slice(1) + (d.outcome.length ? ` → ${d.outcome.join(", ")}` : "");

function mapNodeHtml(n, p, focus, tray = []) {
  const goal = n.kind === "goal";
  const kept = goal && n.condition && n.status === "active";
  const sub = goal ? (kept ? CONDITION[condOf(n)][0] : n.status === "active" ? "" : GOAL_STATUS[n.status])
    : outcomeWords(n);
  const cls = `${n.kind} ${esc(n.status)} ${kept ? `cond-${esc(condOf(n))}` : ""} ${n.id === focus ? "focus" : ""} ${n.context ? "context" : ""}`;
  const attrs = `href="/${goal ? "g" : "d"}/${esc(n.id)}" data-nav draggable="false" title="${esc(`${n.id}: ${n.title}${n.context ? " (doesn't have the tag: shown because what does leads up to it)" : ""}`)}"`;
  const inner = `<span class="mn-top">${goal ? icon(n.condition ? "shield" : "target", 12) : statusIcon(n, 12)}<span>${goal ? (n.condition ? "Standard " : "Goal ") : ""}${esc(n.id)}</span>
      ${n.changed ? `<span class="mn-changed" title="Changed its mind ${n.changed} time${n.changed > 1 ? "s" : ""}">${icon("rotate", 11)}${n.changed}</span>` : ""}</span>
    <span class="mn-title">${esc(n.title)}</span>
    ${sub ? `<span class="mn-sub">${esc(sub)}</span>` : ""}`;
  const pos = `left:${p.x}px;top:${p.y}px;height:${p.h}px`;
  if (!tray.length) return `<a ${attrs} class="mnode ${cls}" data-node="${esc(n.id)}" style="${pos}">${inner}</a>`;
  return `<div class="mnode ${cls} has-tray" data-node="${esc(n.id)}" style="${pos}"><a ${attrs} class="mn-head">${inner}</a>
    <div class="mtray">${tray.map((t) => t.d ? trayRowHtml(t.d, focus)
      : `<button class="tfold ${t.settled ? "settled" : ""}" data-action="map-fold" data-key="${esc(t.fold)}" aria-expanded="${t.open}"${t.title ? ` title="${esc(t.title)}"` : ""}>${t.settled ? icon("chevron", 12) : ""}<span>${esc(t.text)}</span></button>`).join("")}</div></div>`;
}

function trayRowHtml(d, focus) {
  const sub = outcomeWords(d);
  return `<a href="/d/${esc(d.id)}" data-nav draggable="false" class="trow ${esc(d.status)} ${d.id === focus ? "focus" : ""} ${d.context ? "context" : ""}" data-node="${esc(d.id)}"
      title="${esc(`${d.id}: ${d.title}\n${sub}${d.changed ? `\nChanged its mind ${d.changed} time${d.changed > 1 ? "s" : ""}` : ""}`)}">${statusIcon(d, 12)}<span class="tr-id">${esc(d.id)}</span><span class="tr-title">${esc(d.title)}</span>${d.changed ? `<span class="mn-changed">${icon("rotate", 11)}${d.changed}</span>` : ""}</a>`;
}

// The map last drawn, so folding a tray can draw it again without asking the server.
let shownMap = null;

// Which map this is: the whole one with its filters, or the part of it on a goal's page. Cards moved by hand and
// where the canvas was panned and zoomed to are kept per map, since each is laid out differently.
function mapKey(focus) {
  if (location.pathname !== "/map") return location.pathname;
  return ["map", S.space, mapTags().join(","), focus, new URLSearchParams(location.search).get("all") === "1"].join("|");
}
function movedCards(key) {
  try { return JSON.parse(storage(`mapCards.${key}`) || "{}"); } catch { return {}; }
}
const mapViews = new Map();  // key -> {x, y, k}: the canvas's pan and zoom, for as long as the page is open

const edgePath = (a, b) => {
  const x1 = a.x + MAP.w / 2, y1 = a.y, x2 = b.x + MAP.w / 2, y2 = b.y + b.h, m = (y1 + y2) / 2;
  return `M${x1} ${y1}C${x1} ${m} ${x2} ${m} ${x2} ${y2}`;
};

function mapHtml(g, { focus } = {}) {
  if (!g.nodes.length) return "";
  const { nodes, edges, trays } = mapTrays(g);
  const items = new Map([...trays].map(([id, list]) => [id, trayItems(id, list, focus)]));
  const L = layoutMap({ nodes, edges }, (n) => MAP.h + trayHeight(items.get(n.id) || []));
  const key = mapKey(focus);
  const moved = movedCards(key);
  for (const [id, [x, y]] of Object.entries(moved)) if (L.at.has(id)) Object.assign(L.at.get(id), { x, y });
  shownMap = { g, focus, L, key };
  const paths = L.edges.map((e) =>
    `<path class="medge ${e.kind}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" d="${edgePath(L.at.get(e.from), L.at.get(e.to))}"/>`).join("");
  // Every link, rows' included, for tracing what led to what.
  const links = g.edges.map((e) => [e.from, e.to]);
  const tidy = Object.keys(moved).some((id) => L.at.has(id));
  return `<div class="map-view" style="height:min(74vh, ${L.height + 60}px)">
    <div class="map" style="width:${L.width}px;height:${L.height}px" data-links="${esc(JSON.stringify(links))}">
      <svg class="medges" width="${L.width}" height="${L.height}" aria-hidden="true">${paths}</svg>
      ${L.nodes.map((n) => mapNodeHtml(n, L.at.get(n.id), focus, items.get(n.id))).join("")}</div>
    <div class="map-zoom" role="toolbar" aria-label="Map view">
      <button class="icon-btn" data-zoom="out" title="Zoom out (⌘/Ctrl + scroll, or pinch)" aria-label="Zoom out">${icon("minus", 15)}</button>
      <button class="map-pct" data-zoom="actual" title="Actual size">100%</button>
      <button class="icon-btn" data-zoom="in" title="Zoom in (⌘/Ctrl + scroll, or pinch)" aria-label="Zoom in">${icon("plus", 15)}</button>
      <button class="icon-btn" data-zoom="fit" title="Fit the whole map" aria-label="Fit the whole map">${icon("fit", 15)}</button>
      <button class="btn small ghost" data-zoom="tidy" title="Put the cards you moved back where the map lays them out" ${tidy ? "" : "hidden"}>${icon("undo", 13)}Tidy up</button>
    </div></div>`;
}

// Draw the map again where the canvas was, after a tray folds or the cards are tidied up.
function redrawMap() {
  const view = $(".map-view");
  if (!view || !shownMap) return;
  const parent = view.parentElement;
  view.outerHTML = mapHtml(shownMap.g, { focus: shownMap.focus });
  bindMaps(parent);
}

function foldTray(key) {
  S.mapUnfolded.has(key) ? S.mapUnfolded.delete(key) : S.mapUnfolded.add(key);
  redrawMap();
  $(".map-view")?.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus({ preventScroll: true });
}

const mapLegend = () => `<div class="map-legend" aria-hidden="true">
  <span><i class="lg goal"></i>Goal, with the decisions toward it</span><span><i class="lg decision"></i>Decision linked to others</span>
  <span><svg width="26" height="8"><path class="medge toward" d="M0 4H26"/></svg>step toward</span>
  <span><svg width="26" height="8"><path class="medge depends_on" d="M0 4H26"/></svg>depends on</span>
  <span>${icon("rotate", 12)}changed its mind</span></div>`;

// Hovering or focusing a node, or a decision in a goal's card, lights up everything that led to it and
// everything it led to.
function bindTracing(map) {
  const ups = {}, downs = {};
  for (const [from, to] of JSON.parse(map.dataset.links)) { (ups[from] ||= []).push(to); (downs[to] ||= []).push(from); }
  const reach = (id, adj, seen) => { for (const n of adj[id] || []) if (!seen.has(n)) { seen.add(n); reach(n, adj, seen); } return seen; };
  let current = null;
  const trace = (id) => {
    if (id === current) return;
    current = id;
    map.classList.toggle("tracing", !!id);
    if (!id) return;
    const keep = new Set([id, ...reach(id, ups, new Set()), ...reach(id, downs, new Set())]);
    map.querySelectorAll("[data-node]").forEach((n) => n.classList.toggle("lit", keep.has(n.dataset.node)));
    map.querySelectorAll(".medge").forEach((p) => p.classList.toggle("lit", keep.has(p.dataset.from) && keep.has(p.dataset.to)));
  };
  const at = (e) => e.target.closest(".trow, .mnode")?.dataset.node || null;
  map.addEventListener("pointerover", (e) => trace(at(e)));
  map.addEventListener("pointerleave", () => trace(null));
  map.addEventListener("focusin", (e) => trace(at(e)));
  map.addEventListener("focusout", () => trace(null));
}

// The map is a canvas: drag the background to pan, ⌘/Ctrl + scroll or pinch to zoom, and drag a card
// to move it. Where cards were moved to is kept in this browser, per map; "Tidy up" lays them out again.
const ZOOM = { min: 0.1, max: 2, step: 1.25 };
function bindMaps(root = $("#main")) {
  const view = root.querySelector(".map-view");
  if (!view || !shownMap) return;
  const map = view.querySelector(".map"), pct = view.querySelector(".map-pct");
  const { L, key } = shownMap;
  bindTracing(map);
  const clamp = (k) => Math.min(ZOOM.max, Math.max(ZOOM.min, k));
  let v = mapViews.get(key);
  const apply = () => {
    map.style.transform = `translate(${v.x}px, ${v.y}px) scale(${v.k})`;
    view.style.backgroundPosition = `${v.x}px ${v.y}px`;
    view.style.backgroundSize = `${18 * v.k}px ${18 * v.k}px`;
    pct.textContent = `${Math.round(v.k * 100)}%`;
    mapViews.set(key, v);
  };
  const bounds = () => {
    const ps = [...L.at.values()];
    const x = Math.min(...ps.map((p) => p.x)), y = Math.min(...ps.map((p) => p.y));
    return { x, y, w: Math.max(...ps.map((p) => p.x)) + MAP.w - x, h: Math.max(...ps.map((p) => p.y + p.h)) - y };
  };
  const fit = (least = ZOOM.min, top = false) => {
    const b = bounds(), W = view.clientWidth, H = view.clientHeight, pad = MAP.pad;
    const k = clamp(Math.max(least, Math.min((W - 2 * pad) / b.w, (H - 2 * pad) / b.h, 1)));
    // What doesn't fit starts at the top left, or as far along as it takes to have the first root in the middle.
    const root = [...L.at.values()].sort((p, q) => p.y - q.y || p.x - q.x)[0];
    const along = Math.max(W - pad - (b.x + b.w) * k, Math.min(pad - b.x * k, W / 2 - (root.x + MAP.w / 2) * k));
    v = { k, x: b.w * k <= W - 2 * pad ? (W - b.w * k) / 2 - b.x * k : along,
          y: b.h * k <= H - 2 * pad && !top ? (H - b.h * k) / 2 - b.y * k : pad - b.y * k };
    apply();
  };
  const zoomAt = (k, cx = view.clientWidth / 2, cy = view.clientHeight / 2) => {
    k = clamp(k);
    v = { k, x: cx - (cx - v.x) * k / v.k, y: cy - (cy - v.y) * k / v.k };
    apply();
  };
  // Bring a card into view if it's outside it.
  const show = (el, row) => {
    const p = L.at.get(el.dataset.node), W = view.clientWidth, H = view.clientHeight;
    const top = p.y + (row ? row.offsetTop + el.querySelector(".mtray").offsetTop : 0), h = row ? TRAY.row : Math.min(p.h, H / v.k);
    const sx = v.x + p.x * v.k, sy = v.y + top * v.k;
    if (sx >= 0 && sx + MAP.w * v.k <= W && sy >= 0 && sy + h * v.k <= H) return;
    v = { ...v, x: W / 2 - (p.x + MAP.w / 2) * v.k, y: H / 2 - (top + h / 2) * v.k };
    apply();
  };
  if (v) apply();
  else {
    // Start with the focused card in view at full size, else with as much of the map as can still be read.
    const row = map.querySelector(".trow.focus"), f = map.querySelector(".mnode.focus") || row?.closest(".mnode");
    fit(0.5, true);
    if (f) { zoomAt(1); show(f, row); }
  }

  view.addEventListener("click", (e) => {
    const b = e.target.closest("[data-zoom]");
    if (!b) return;
    const z = b.dataset.zoom;
    if (z === "in" || z === "out") zoomAt(v.k * (z === "in" ? ZOOM.step : 1 / ZOOM.step));
    else if (z === "actual") zoomAt(1);
    else if (z === "fit") fit();
    else if (z === "tidy") { storage(`mapCards.${key}`, null); redrawMap(); }
  });
  // Scrolling is left to the page, so the map is no trap; with ⌘/Ctrl (or a pinch, which comes as one) it zooms.
  view.addEventListener("wheel", (e) => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    const r = view.getBoundingClientRect(), unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? r.height : 1;
    const d = Math.max(-50, Math.min(50, e.deltaY * unit));
    zoomAt(v.k * Math.exp(-d * 0.008), e.clientX - r.left, e.clientY - r.top);
  }, { passive: false });
  // Tabbing to a card brings it into view; a click's focus doesn't, or the canvas would move under the pointer.
  view.addEventListener("focusin", (e) => {
    const card = e.target.closest(".mnode");
    if (card && e.target.matches(":focus-visible")) show(card, e.target.closest(".trow"));
  });

  // Dragging: the background pans, a card moves. A press that hardly moves is still a click.
  const pointers = new Map();
  let drag = null, dragged = false;
  const local = (e) => { const r = view.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
  const pinch = () => {
    const [a, b] = [...pointers.values()];
    return { d: Math.hypot(a.x - b.x, a.y - b.y) || 1, x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
  };
  const moveEdges = (id) => map.querySelectorAll(`.medge[data-from="${CSS.escape(id)}"], .medge[data-to="${CSS.escape(id)}"]`)
    .forEach((p) => p.setAttribute("d", edgePath(L.at.get(p.dataset.from), L.at.get(p.dataset.to))));
  view.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.target.closest(".map-zoom")) return;
    pointers.set(e.pointerId, local(e));
    dragged = false;
    if (pointers.size === 2) {
      drag?.card?.classList.remove("dragging");
      const p = pinch();
      drag = { pinch: p, v: v };
      return;
    }
    // A finger always pans: on a phone the cards leave little background to drag.
    const card = e.pointerType === "touch" ? null : e.target.closest(".mnode");
    drag = { start: local(e), v, card, from: card && { ...L.at.get(card.dataset.node) }, moved: false };
  });
  view.addEventListener("pointermove", (e) => {
    if (!drag || !pointers.has(e.pointerId)) return;
    pointers.set(e.pointerId, local(e));
    if (drag.pinch) {
      if (pointers.size < 2) return;
      const p = pinch(), k = clamp(drag.v.k * p.d / drag.pinch.d);
      const cx = (drag.pinch.x - drag.v.x) / drag.v.k, cy = (drag.pinch.y - drag.v.y) / drag.v.k;
      v = { k, x: p.x - cx * k, y: p.y - cy * k };
      return apply();
    }
    const now = local(e), dx = now.x - drag.start.x, dy = now.y - drag.start.y;
    if (!drag.moved) {
      if (Math.hypot(dx, dy) < 4) return;
      drag.moved = true;
      view.setPointerCapture(e.pointerId);
      (drag.card || view).classList.add(drag.card ? "dragging" : "panning");
    }
    if (!drag.card) { v = { ...drag.v, x: drag.v.x + dx, y: drag.v.y + dy }; return apply(); }
    const id = drag.card.dataset.node, p = L.at.get(id);
    Object.assign(p, { x: Math.round(drag.from.x + dx / v.k), y: Math.round(drag.from.y + dy / v.k) });
    drag.card.style.left = `${p.x}px`;
    drag.card.style.top = `${p.y}px`;
    moveEdges(id);
  });
  const end = (e) => {
    if (!pointers.delete(e.pointerId) || !drag) return;
    if (drag.pinch) { dragged = true; if (!pointers.size) drag = null; return; }
    if (drag.moved) {
      dragged = true;
      view.classList.remove("panning");
      if (drag.card) {
        drag.card.classList.remove("dragging");
        const id = drag.card.dataset.node, p = L.at.get(id);
        storage(`mapCards.${key}`, JSON.stringify({ ...movedCards(key), [id]: [p.x, p.y] }));
        view.querySelector('[data-zoom="tidy"]').hidden = false;
      }
    }
    drag = null;
  };
  view.addEventListener("pointerup", end);
  view.addEventListener("pointercancel", end);
  // The click that ends a drag doesn't open what was dragged.
  view.addEventListener("click", (e) => { if (dragged) { e.preventDefault(); e.stopPropagation(); dragged = false; } }, true);
}

// Goals as an outline: each under the goals it serves (one serving several shows under each).
function goalTreeHtml(goals) {
  const ids = new Set(goals.map((g) => g.id));
  const under = (parent) => goals.filter((g) => parent ? g.serves.includes(parent) : !g.serves.some((s) => ids.has(s)));
  const row = (g) => {
    const n = g.decisions;
    const kids = under(g.id);
    return `<li><a href="/g/${esc(g.id)}" data-nav class="gt-row ${esc(g.status)}">${goalIcon(g)}<span class="gt-id">${esc(g.id)}</span><span class="gt-title">${esc(g.title)}</span>
      <span class="gt-meta">${g.status !== "active" ? `${GOAL_STATUS[g.status]} · ` : g.condition ? `${CONDITION[condOf(g)][0]} · ` : ""}${n.total ? `${n.total} decision${n.total === 1 ? "" : "s"}${n.open ? `, ${n.open} open` : ""}` : "no decisions yet"}</span></a>
      ${kids.length ? `<ul>${kids.map(row).join("")}</ul>` : ""}</li>`;
  };
  return `<ul class="goal-tree">${under(null).map(row).join("")}</ul>`;
}

const refChip = (id, title) => `<a class="chip ref" href="/${id.startsWith("G") ? "g" : "d"}/${esc(id)}" data-nav title="${esc(title || "")}">${esc(id)}</a>`;

function insightsHtml(ins) {
  const titleOf = (id) => S.list.find((d) => d.id === id)?.title || S.goals.find((g) => g.id === id)?.title || "";
  const chips = (ids) => ids.map((id) => refChip(id, titleOf(id))).join("");
  const dead = ins.dead_ends.length ? `<div class="table-scroll stack"><table class="plain insight-table">
      <tr><th>Option</th><th class="num" title="Decisions that picked it">Picked</th><th class="num" title="Picked, then changed or withdrawn">Reversed</th>
        <th class="num" title="Picked for a goal that was later abandoned">Goal abandoned</th><th class="num" title="Ruled out, of the times it was offered">Ruled out</th><th>Where</th></tr>
      ${ins.dead_ends.map((x) => `<tr><td><strong>${esc(x.label)}</strong>${x.dead_end_rate != null ? `<div class="muted small">${Math.round(x.dead_end_rate * 100)}% of picks were dead ends</div>` : ""}</td>
        <td data-th="Picked" class="num">${x.picked}</td><td data-th="Reversed" class="num ${x.reversed ? "bad" : ""}">${x.reversed || "—"}</td><td data-th="Goal abandoned" class="num ${x.abandoned ? "bad" : ""}">${x.abandoned || "—"}</td>
        <td data-th="Ruled out" class="num">${x.ruled_out ? `${x.ruled_out} of ${x.offered}` : "—"}</td>
        <td data-th="Where"><div class="chips">${x.decisions.map((d) => `<a class="chip ref ${esc(d.outcome)}" href="/d/${esc(d.decision)}" data-nav title="${esc(`${d.title}: ${d.outcome.replace("_", " ")}${d.reason ? ` (${d.reason})` : ""}`)}">${esc(d.decision)}</a>`).join("")}</div></td></tr>`).join("")}
    </table></div>` : `<p class="muted small">None yet. Options show up here once picking them didn't hold, or they keep being ruled out.</p>`;
  const turns = ins.reversals.length ? ins.reversals.map((x) => `<div class="reversal">
      <div class="rv-head"><a href="/d/${esc(x.decision)}" data-nav class="dep-title"><span class="dep-id">${esc(x.decision)}</span><span class="dep-name">${esc(x.title)}</span></a>
        <span class="muted small nowrap" title="${esc(fullTime(x.at))}">${esc(x.by)} · ${ago(x.at)}</span></div>
      <div class="rv-turn"><s>${esc(x.from.join(", "))}</s>${icon("arrow-right", 14)}<strong>${x.withdrawn ? "withdrawn" : esc(x.to.join(", "))}</strong></div>
      ${x.note ? `<div class="rv-note">“${esc(x.note)}”</div>` : ""}
      <div class="rv-links">
        ${x.upstream.length ? `<span>Led there by ${chips(x.upstream)}</span>` : ""}
        ${x.invalidated.length ? `<span class="warn">Already decided on top of it ${chips(x.invalidated)}</span>` : ""}
        ${x.goals.length ? `<span>Toward ${chips(x.goals)}</span>` : ""}
        <a href="/map?focus=${esc(x.decision)}" data-nav>Trace on the map</a></div></div>`).join("")
    : `<p class="muted small">No decision has changed its mind yet.</p>`;
  const sunk = ins.abandoned_goals.length ? ins.abandoned_goals.map((x) => `<div class="dep"><a href="/g/${esc(x.goal)}" data-nav class="dep-title">${goalIcon({ status: "abandoned" })}<span class="dep-id">${esc(x.goal)}</span><span class="dep-name">${esc(x.title)}</span></a>
      <span class="dep-effect">${x.decisions} decision${x.decisions === 1 ? "" : "s"} went into it</span>${x.note ? `<div class="dep-note">${esc(x.note)}</div>` : ""}</div>`).join("")
    : `<p class="muted small">No goal has been abandoned.</p>`;
  return `<section class="block insights" aria-labelledby="ins-h"><div class="block-head"><h2 id="ins-h">What the history says</h2></div>
    <h3 class="dep-head">Dead ends</h3>
    <p class="section-note">Options that were picked and didn't hold, were picked for a goal that was then abandoned, or keep being ruled out. Matched by label across decisions. Think twice before spending time on them again.</p>
    ${dead}
    <h3 class="dep-head">Changes of mind</h3>
    <p class="section-note">Each time a decision was changed or withdrawn after it was made: what led there, and what had already been decided on top of it.</p>
    ${turns}
    <h3 class="dep-head">Abandoned goals</h3>
    ${sunk}
  </section>`;
}

async function renderMap() {
  const params = new URLSearchParams(location.search);
  const focus = params.get("focus") || "";
  const all = params.get("all") === "1";
  const tags = mapTags();
  const q = new URLSearchParams(), iq = new URLSearchParams();
  // A focused map is what's connected to one thing, whatever space the sidebar shows: links never leave a space.
  if (S.space && !focus) q.set("space", S.space);
  if (S.space) iq.set("space", S.space);
  if (tags.length) { q.set("tags", tags.join(",")); iq.set("tags", tags.join(",")); }
  if (focus) q.set("focus", focus);
  if (all) q.set("all", "1");
  const [g, ins] = await Promise.all([api("GET", `/api/graph?${q}`), api("GET", `/api/insights?${iq}`)]);
  if (location.pathname !== "/map") return;
  const shown = new Set(g.nodes.map((n) => n.id));
  const goals = S.goals.filter((x) => inSpace(x) && (!tags.length || shown.has(x.id)));
  // Every tag in this space; decisions count too, since agents tag them.
  const known = [...new Set([...tags, ...[...S.goals, ...S.list].filter(inSpace).flatMap((x) => x.tags || [])])].sort();
  const main = $("#main");
  const scroll = main.scrollTop;
  main.innerHTML = `<div class="page wide">
    <div class="map-head"><div><h1 class="d-title">Map</h1>
      <p>Goals are why decisions are made. Each goal serves larger ones, from the vision down to technical goals, and each decision is a step toward one, listed in its card with the settled ones folded. <span class="if-mouse">Hover anything to trace what led to it and what it led to. Drag the background to move around, ⌘/Ctrl + scroll or pinch to zoom, and drag a card to move it.</span><span class="if-touch">Drag to move around and pinch to zoom.</span></p></div>
      <button class="btn primary" data-action="new-goal">${icon("plus", 15)}New goal</button></div>
    ${known.length ? `<div class="tag-filter" role="group" aria-label="Only show goals and decisions with these tags">
        <span class="tlabel">${icon("filter", 14)}Topics</span>
        ${known.map((t) => `<button class="tagb ${tags.includes(t) ? "on" : ""}" data-action="map-tag" data-tag="${esc(t)}" aria-pressed="${tags.includes(t)}">#${esc(t)}</button>`).join("")}
        ${tags.length ? `<button class="btn small ghost" data-action="map-tags-clear">Show all</button>
          <span class="muted small">Decisions have their goals' tags. Faded: what matches leads up to it.</span>` : ""}</div>` : ""}
    ${g.nodes.length || focus || tags.length ? `<div class="toolbar map-tools">
        ${focus ? `<span class="afchip">Connected to ${esc(focus)}<a href="/map" data-nav aria-label="Show the whole map">${icon("x", 13)}</a></span>` : ""}
        ${tags.length && !g.nodes.length ? `<span class="muted small">Nothing has ${tags.map((t) => `#${esc(t)}`).join(" or ")}${S.space ? ` in ${esc(S.space)}` : ""}.</span>` : ""}
        <label class="check-label small"><input type="checkbox" id="map-all" ${all ? "checked" : ""}> Show decisions without a goal</label>
        <span class="spacer"></span>${mapLegend()}</div>
      ${mapHtml(g, { focus })}`
    : `<div class="empty-state"><span class="es-ic">${icon("target", 24)}</span><h2>No goals yet</h2>
        <p>Start with the vision, then add the goals that serve it. Link decisions to the goal they're a step toward, and the map shows how every choice connects to why it was made.</p>
        <button class="btn primary" data-action="new-goal">${icon("plus", 15)}New goal</button></div>`}
    ${goals.length ? `<section class="block"><div class="block-head"><h2>Goals</h2><span class="count">${goals.filter((x) => x.status === "active").length} active</span></div>${goalTreeHtml(goals)}</section>` : ""}
    ${insightsHtml(ins)}
  </div>`;
  main.scrollTop = scroll;
  $("#map-all")?.addEventListener("change", (e) => {
    const p = new URLSearchParams(location.search);
    if (e.target.checked) p.set("all", "1"); else p.delete("all");
    navigate(`/map${p.toString() ? `?${p}` : ""}`, true);
  });
  bindMaps();
}

// Topics the map is filtered to: the link's, else the last ones picked in this browser.
function mapTags() {
  const raw = new URLSearchParams(location.search).get("tags") ?? storage("mapTags") ?? "";
  return raw.split(",").map((t) => t.trim()).filter(Boolean);
}
function setMapTags(tags) {
  storage("mapTags", tags.length ? tags.join(",") : null);
  const p = new URLSearchParams(location.search);
  if (tags.length) p.set("tags", tags.join(",")); else p.delete("tags");
  navigate(`/map${p.toString() ? `?${p}` : ""}`, true);
}

async function loadGoal(id) {
  const seq = ++loadSeq;
  const [g, ev, graph, ls] = await Promise.all([
    api("GET", `/api/goals/${id}`),
    api("GET", `/api/goals/${id}/events`),
    api("GET", `/api/graph?focus=${encodeURIComponent(id)}`),
    api("GET", `/api/goals/${id}/listeners`),
  ]);
  const resumerOn = (x) => x ? api("GET", resumerOf(x.machine, g.space)).catch(() => null) : null;
  const [resumer, stewardResumer] = await Promise.all([resumerOn(g.proof), resumerOn(g.steward)]);
  if (seq !== loadSeq) return;
  if (S.goal?.id !== g.id) S.editingGoal = S.addingTag = false;
  S.goal = g;
  S.goalResumer = resumer;
  S.stewardResumer = stewardResumer;
  S.goalEvents = ev.events;
  S.goalGraph = graph;
  S.goalListeners = ls.listeners;
  renderGoal();
  renderSidebar();
}

// "linked the issue LIN-42 and unlinked the issue OPS-7", from an `issues` change [was, now].
function issueChangeText(change) {
  if (!change) return "";
  const [was, now] = change;
  const keys = (from, to) => from.filter((i) => !to.some((j) => j.url === i.url)).map((i) => i.key);
  const linked = keys(now, was), unlinked = keys(was, now);
  const renamed = now.flatMap((i) => was.filter((j) => j.url === i.url && j.key !== i.key)
    .map((j) => `renamed the issue ${esc(j.key)} to <strong>${esc(i.key)}</strong>`));
  return [linked.length ? `linked the issue <strong>${esc(linked.join(", "))}</strong>` : "",
          unlinked.length ? `unlinked the issue <strong>${esc(unlinked.join(", "))}</strong>` : "",
          ...renamed].filter(Boolean).join(" and ") || "reordered the issues";
}

const GOAL_EVENT_ICONS = { "goal.created": "sparkle", "goal.updated": "pencil", "goal.achieved": "check", "goal.abandoned": "ban", "goal.retired": "ban", "goal.reactivated": "rotate", "goal.commented": "message", "goal.told": "send", "proof.requested": "play", "proof.started": "play", "proof.passed": "check", "proof.failed": "ban",
  "standard.unchecked": "help", "standard.holding": "check-circle", "standard.notice": "eye", "standard.breached": "ban", "standard.started": "play", "standard.session_ended": "check", "standard.start_failed": "ban", "standard.start_waits": "clock",
  "standard.pause_asked": "clock", "standard.paused": "clock", "standard.pause_declined": "ban", "standard.unpaused": "play",
  "steward.set": "terminal", "steward.updated": "terminal", "steward.appointed": "terminal", "steward.removed": "ban" };
const goalEventIcon = (e) => GOAL_EVENT_ICONS[e.type] || EVENT_ICONS[e.type] || (e.type.startsWith("proof.") ? "shield" : "sparkle");
const goalEventTone = (e) => ["goal.achieved", "proof.passed", "standard.holding"].includes(e.type) ? "resolved"
  : ["goal.abandoned", "proof.failed", "resume.failed", "standard.breached", "standard.start_failed"].includes(e.type) ? "bad" : "";

function goalEventText(e) {
  const x = e.data;
  const quote = (t) => (t ? `<div class="sub">“${esc(t)}”</div>` : "");
  switch (e.type) {
    case "goal.created": return "created this goal";
    case "goal.updated": {
      const c = x.changes;
      const serves = c.serves && (c.serves[1].length ? `made it serve <strong>${esc(c.serves[1].join(", "))}</strong>` : "made it a top-level goal");
      const rest = Object.keys(c).filter((k) => k !== "serves" && k !== "issues");
      return [serves, issueChangeText(c.issues), rest.length ? `edited the ${esc(rest.join(", "))}` : ""].filter(Boolean).join(" and ");
    }
    case "goal.achieved": return `marked it achieved${quote(x.note)}`;
    case "goal.abandoned": return `abandoned it${quote(x.note)}`;
    case "goal.retired": return `retired it: it isn't checked any more${quote(x.note)}`;
    case "standard.unchecked": case "standard.holding": case "standard.notice": case "standard.breached": {
      if (x.unpaused) return `hasn't checked it since its pause: what it was before (${esc(x.from)}) no longer counts`;
      const to = e.type.split(".")[1], from = x.from && x.from !== "unchecked" ? CONDITION[x.from][0].toLowerCase() : "";
      const lasted = from && x.checks ? `, after ${x.checks} check${x.checks === 1 ? "" : "s"} ${from}` : "";
      const why = x.error || x.reason || (x.exit_code != null && to !== "holding" ? `exit ${x.exit_code}` : "");
      return `found it <strong>${CONDITION[to][0].toLowerCase()}</strong>${lasted}${quote(why)}`;
    }
    case "standard.pause_asked": return `asked to pause it until ${esc(whenWords(x.until))}${quote(x.reason)}`;
    case "standard.paused": return `${x.was_until ? `gave its pause another end, ${esc(whenWords(x.until))} instead of ${esc(whenWords(x.was_until))}` : `<strong>paused</strong> it until ${esc(whenWords(x.until))}`}${x.asked_by ? `, as ${esc(x.asked_by)} asked` : ""}: it isn't checked until then${quote(x.reason)}`;
    case "standard.pause_declined": return x.expired ? `dropped the pause ${esc(x.by)} asked for: nobody agreed to it before its end` : x.because ? `dropped the pause ${esc(x.by)} asked for: it's ${esc(x.because)}` : e.actor === x.by ? "took back the pause it asked for" : `declined the pause ${esc(x.by)} asked for`;
    case "standard.unpaused": return x.expired ? "ended its pause, as its time had come: it's checked again" : x.because ? `ended its pause: it's ${esc(x.because)}` : `ended its pause early (it was to last until ${esc(whenWords(x.until))}): it's checked again`;
    case "standard.started": return `started a fresh ${esc(x.agent || "agent")} session for it${x.session_id ? ` <code>${esc(x.session_id)}</code>` : ""}, since it's ${esc(x.condition)}`;
    case "standard.session_ended": return x.lost ? `found the session started for it${x.session_id ? ` <code>${esc(x.session_id)}</code>` : ""} gone, while it's still ${esc(x.condition)}`
      : `saw the session started for it${x.session_id ? ` <code>${esc(x.session_id)}</code>` : ""} end${x.exit_code ? ` (exit ${esc(x.exit_code)})` : ""}, while it's still ${esc(x.condition)}`;
    case "standard.start_waits": return `held the session for it until ${esc(new Date(x.until).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" }))}: its sessions start only between ${esc(x.between.join(" and "))}, ${esc(x.machine)}'s time`;
    case "standard.start_failed": return `couldn't start a session for it${quote(x.error)}`;
    case "goal.reactivated": return `made it active again${quote(x.note)}`;
    case "goal.commented": return `commented<div class="comment">${esc(x.text)}</div>`;
    case "goal.told": return `commented, for the agent<div class="comment">${esc(x.text)}</div>`;
    case "proof.proposed": if (x.proof.every) return `proposed how to check it: <code>${esc(x.proof.command)}</code>, ${everyWords(x.proof.every)}`;
      return `proposed how to prove it${x.proof.command ? `: <code>${esc(x.proof.command)}</code>` : ""}${x.proof.judged ? ", judged by looking at the result" : ""}${x.proof.visuals?.length ? ` (${x.proof.visuals.length} visual${x.proof.visuals.length === 1 ? "" : "s"})` : ""}`;
    case "proof.changed": return `changed the proof (${esc(x.changed.join(", "))})${x.was_agreed ? ", so it has to be agreed on again" : ""}`;
    case "proof.agreed": return `agreed to the proof <code>${esc(x.hash.slice(0, 12))}</code>`;
    case "proof.ready": return `flagged it as achieved${x.visuals?.length ? `, with ${x.visuals.length} picture${x.visuals.length === 1 ? "" : "s"} of the result` : ""}${quote(x.note)}`;
    case "proof.not_ready": return `took back that it's achieved${quote(x.note)}`;
    case "proof.requested": return "asked for the proof";
    case "proof.started": return "started running the proof";
    case "proof.ran": return `ran the proof: its result waits for a verdict${x.visuals?.length ? ` (${x.visuals.length} visual${x.visuals.length === 1 ? "" : "s"})` : ""}`;
    case "proof.passed": return x.judged ? `looked at the result and passed it${quote(x.reason)}` : "ran the proof, and it passed";
    case "proof.failed": return x.judged ? `looked at the result and failed it${x.wrong_proof ? ": the proof itself was wrong" : ""}${quote(x.reason)}`
      : `${x.exit_code == null ? "couldn't run the proof" : "ran the proof, and it failed"}${quote(x.error || `exit ${x.exit_code}`)}`;
    case "proof.removed": return "removed the proof";
    case "proof.retargeted": return x.widened ? `gave the sessions it starts ${x.widened.join() === "instructions" ? "other instructions than were" : "more than was"} agreed to (${esc(x.widened.join(", "))})${x.start ? `: ${esc(x.start.agent)} sessions in <code>${esc(x.start.cwd || "~")}</code> on ${esc(x.start.machine)}, with permissions ${leashHtml(x.start)}${x.start.instructions ? ", told to follow the standard's own instructions" : ""}` : ""}. It has to be agreed on again`
      : "start" in x && !x.resume ? (x.start ? `made it start ${esc(x.start.agent)} sessions in <code>${esc(x.start.cwd || "~")}</code> when it's ${esc(x.start.on.join(" or "))}, with permissions ${leashHtml(x.start)}` : "made it start no sessions")
      : "start" in x ? `changed the sessions it wakes or starts${x.start ? `: a new ${esc(x.start.agent)} session when it's ${esc(x.start.on.join(" or "))}, with permissions ${leashHtml(x.start)}` : ": it starts none"}`
      : `made the ${esc(x.resume?.agent || "agent")} session <code>${esc(x.resume?.session_id || "")}</code> the one to tell how it goes`;
    case "permissions.asked": case "permissions.allowed": case "permissions.declined": case "permissions.lapsed": return permissionText(e);
    case "steward.set": return `took the goal on: the ${esc(x.steward.agent)} session <code>${esc(x.steward.session_id.slice(0, 8))}</code> on ${esc(x.steward.machine)} is its steward${x.previous ? `, after <code>${esc(x.previous.slice(0, 8))}</code>` : ""}`;
    case "steward.updated": return `changed what the steward has: it works in <code>${esc(x.steward.cwd || "~")}</code>, with permissions ${leashHtml(x.steward)}`;
    case "steward.appointed": return `appointed a new ${esc(x.steward.agent)} session its steward, in <code>${esc(x.steward.cwd)}</code> on ${esc(x.steward.machine)}, with permissions ${leashHtml({ ...x.steward, appointed: false, permissions_set: false }).replace(", as the session had them", "")}`;
    case "steward.removed": return "removed its steward";
    case "resume.started": return heardAtWork(x, "the steward") || (x.window ? `woke the steward in ${esc(x.window.client)}` : "started the steward's session on it");
    case "resume.queued": return "queued the message in the open Codex thread";
    case "resume.finished": return "told the steward";
    case "resume.failed": return `couldn't start the steward's session${quote(x.error || (x.exit_code != null ? `exit ${x.exit_code}` : ""))}`;
    case "resume.skipped": return `left it to the live session to hear${quote(x.reason)}`;
    case "resume.waiting": return `${x.told ? "passed it on to the steward's run" : "held off waking the steward"}${quote(x.reason)}`;
    case "resume.manual": return "told the steward by hand";
    case "resume.requested": return `asked for the steward to be woken again${quote(x.note)}`;
    default: return esc(e.type);
  }
}

function goalStatusHtml(g) {
  if (g.status === "active") return "";
  const achieved = g.status === "achieved";
  return `<div class="outcome ${achieved ? "" : "cancelled"}">${icon(achieved ? "check-circle" : "ban", 20)}<div style="flex:1;min-width:0">
    <div class="o-label">${GOAL_STATUS[g.status]}</div>
    <div class="o-pick">${g.status_note ? esc(g.status_note) : achieved ? "Done" : g.status === "retired" ? "No longer kept" : "No longer pursued"}</div>
    <div class="note" title="${esc(fullTime(g.closed_at))}">${ago(g.closed_at)}</div></div>
    <button class="btn small" data-action="goal-status" data-status="active">${icon("rotate", 14)}Reactivate</button></div>`;
}

// The goal's steward: the one session that's woken when the user agrees to the proof, when it has run, and with their
// comments. It says whether anybody listens, and where the latest news to it stands: like a decision's requester
// (resumeHtml), it's woken by the resumer on its own machine, with a cap on failures in a row.
function stewardHtml(g) {
  const r = g.steward, st = g.steward_state, active = g.status === "active";
  const appointBtn = (primary) => `<button class="btn small ${primary ? "primary" : "ghost"}" data-action="steward-appoint" title="Start a new agent session that tends this goal">${icon(primary ? "play" : "rotate", 14)}${primary ? "Appoint a steward…" : "Appoint another…"}</button>`;
  if (!r) return !active ? "" : `<section class="block steward"><div class="block-head"><h2>Steward</h2></div>
    <div class="callout warn" style="margin-top:0">${icon("help", 18)}
      <div class="callout-main"><div><strong class="c-title">Nobody is listening</strong> <span class="muted">· No agent session is on this goal, so nobody ${g.proof && !g.proof.agreed ? "starts when you agree to its proof, or " : ""}answers your comments. Appoint one, or give an agent session ${esc(g.id)}: it takes the goal on with <code>decide goal steward ${esc(g.id)}</code>.</span></div></div>
      <div class="callout-actions">${appointBtn(true)}</div></div></section>`;
  const agent = esc(r.agent), rs = S.stewardResumer || {}, where = `the ${agent} session on ${esc(r.machine)}`;
  const news = { "proof.failed": "that the proof failed", "proof.passed": "that the proof passed", "proof.agreed": "that you agreed to the proof", "goal.told": "your comment", "permissions.allowed": "what you allowed", "permissions.declined": "what you declined" }[st.trigger] || "the news";
  const doing = { "proof.failed": "fixing what failed", "proof.passed": "carrying on after the proof passed", "proof.agreed": "doing the work you agreed to", "goal.told": "working on your comment", "permissions.allowed": "carrying on with what you allowed", "permissions.declined": "carrying on without what you declined" }[st.trigger] || "working on it";
  const born = st.trigger === "steward.appointed";
  const copyBtn = `<button class="btn small" data-action="goal-copy-resume">${icon("terminal", 14)}${g.steward_command ? "Copy resume command" : "Copy session ID"}</button>`;
  const stale = st.status === "pending" && Date.now() - new Date(st.since).getTime() > 60000;
  let cls = "", ic = "terminal", title, text = "", actions = "";
  switch (st.status) {
    case "armed":
      title = "Listening"; ic = "check-circle"; cls = "ok";
      text = `${where[0].toUpperCase()}${where.slice(1)} hears ${!active ? "" : g.kind === "standard" ? "when you agree to the check, and " : "when you agree to the proof, how it goes, and "}what you send it.`;
      break;
    case "pending":
      if (stale || !rs.online) { cls = "warn"; ic = "clock"; title = born ? "Not started yet" : "Not told yet"; text = `${where[0].toUpperCase()}${where.slice(1)} ${born ? "starts" : `hears ${news}`} when that machine's resumer picks it up.${requestedText(st)}`; actions = againBtn(g.id, st) + (born ? "" : copyBtn); }
      else { ic = "play"; title = born ? "Starting…" : "Waking…"; text = `${born ? `Starting ${where}` : `Telling ${where} ${news}${st.requested ? " again" : ""}`}.${requestedText(st)}`; }
      break;
    case "waiting": {
      const w = waitingText(st, agent);
      cls = w.told ? "" : "warn"; ic = "clock"; title = w.told ? "Told" : "Waits to be told"; text = w.text;
      if (w.live) actions = `<button class="btn small primary" data-action="goal-copy-prompt">${icon("copy", 14)}Copy message</button><button class="btn small ghost" data-action="goal-mark-resumed">Mark resumed</button>`;
      break;
    }
    case "started": ic = "play"; title = "Working"; text = born ? `You appointed it: ${where} started ${ago(st.since)}.${whereText(st)}` : `${where[0].toUpperCase()}${where.slice(1)} is ${doing}, since ${ago(st.since)}.${whereText(st)}`; break;
    case "queued": title = "Queued in Codex"; text = queuedText(st); break;
    case "finished": cls = "ok"; ic = "check-circle"; title = "Listening"; text = `${where[0].toUpperCase()}${where.slice(1)} ${born ? "read up on the goal" : `heard ${news}`} ${ago(st.since)}, and is woken by the next thing that happens.`; break;
    case "failed": cls = "bad"; ic = "ban"; title = born ? "Couldn't start" : "Couldn't be woken"; text = `${where[0].toUpperCase()}${where.slice(1)} failed ${ago(st.since)}${st.detail?.error ? `: ${esc(st.detail.error)}` : ""}. ${born ? "Try again, or appoint another." : `It may not have heard ${news}.`}`; actions = againBtn(g.id, st) + copyBtn; break;
    case "skipped": cls = "ok"; ic = "check-circle"; title = "Listening"; text = `${where[0].toUpperCase()}${where.slice(1)} heard ${news} live.`; break;
    case "manual": cls = "ok"; ic = "check-circle"; title = "Listening"; text = `You told ${where} yourself ${ago(st.since)}.`; break;
    case "held": { const h = heldParts(st.wait, agent); cls = h.cls || ""; ic = h.ic || "clock"; title = h.title; text = h.text; actions = h.actions || ""; break; }
    case "capped": cls = "bad"; ic = "ban"; title = "Not told"; text = `The proof has failed ${st.failures} times in a row, and an agent is woken for at most ${st.max_failures}. Look into it, or resume it anyway; a new proof or a pass starts the count over.`; actions = againBtn(g.id, st, false) + copyBtn; break;
  }
  // Nothing left to tell it, but what comes next can't reach it.
  if (title === "Listening" && !rs.online) { cls = "warn"; ic = "clock"; title = "Not reachable now"; text += ` What you ${active ? "agree to and " : ""}write here waits until that machine's resumer is back.`; }
  return `<section class="block steward"><div class="block-head"><h2>Steward</h2><span class="spacer"></span>
      ${active ? appointBtn(false) : ""}<button class="btn small ghost danger" data-action="steward-remove">Remove</button></div>
    <div class="callout ${cls}" style="margin-top:0">${icon(ic, 18)}
      <div class="callout-main"><div><strong class="c-title">${title}</strong> <span class="muted">· ${text}</span></div>${progressHtml(st.status === "held" ? st.wait.resume_state : st)}</div>
      ${actions ? `<div class="callout-actions">${actions}</div>` : ""}</div>
    <details class="steward-more"><summary>Where it works, and what it may do</summary><dl class="kv">
      <dt>Session</dt><dd>${sessionLink(r, `<code>${esc(r.session_id.slice(0, 8))}</code>`)} · ${r.appointed ? "you appointed it" : "it took the goal on"}</dd>
      <dt>Runs on</dt><dd>${esc(r.machine)} · ${resumerState(rs, "resumer ")}</dd>
      ${r.cwd ? `<dt>Works in</dt><dd><code>${esc(r.cwd.replace(/^\/(Users|home)\/[^/]+/, "~"))}</code></dd>` : ""}
      <dt>Permissions</dt><dd>${leashHtml(r, g.leash)}</dd></dl></details>
  </section>`;
}

// What a session the user starts may do, the usual one first. Nobody watches it, so it's said in words.
const APPOINT_MODES = {
  "claude-code": [["acceptEdits", "Edit files in its folder, and run decide (acceptEdits)"], ["auto", "Also what Claude's safety check lets through (auto)"], ["bypassPermissions", "Anything, without asking (bypassPermissions)"]],
  codex: [["workspace-write", "Edit files and run commands in its folder (workspace-write)"], ["danger-full-access", "Anything, without asking (danger-full-access)"], ["read-only", "Only read (read-only)"]],
};

// The user picks where a new steward works and what it may do; the resumer on that machine starts it.
async function appointSteward(g) {
  let places, resumers;
  try { [{ places }, { resumers }] = await Promise.all([api("GET", `/api/goals/${g.id}/steward/places`), api("GET", `/api/resumer?space=${encodeURIComponent(g.space)}`)]); }
  catch (e) { return toast(e.message || String(e), { error: true }); }
  // The space's own resumer and the admin's can be on one machine: the one heard last speaks for it.
  resumers = resumers?.filter((x, i) => resumers.findIndex((y) => y.machine === x.machine) === i);
  if (!resumers?.length) return ask({ title: "No machine to start it on", ok: "Close", cancel: "",
    body: `<p>A new session is started by a resumer, and none has checked in since the server started. Run <code>decide resumer run</code> on the machine it should work on.</p>` });
  const known = places.filter((p) => resumers.some((x) => x.machine === p.machine));
  const first = known.find((p) => resumers.find((x) => x.machine === p.machine).online) || known[0]
    || { machine: (resumers.find((x) => x.online) || resumers[0]).machine, agent: "claude-code", cwd: "" };
  const v = await ask({ title: `Appoint a steward for ${g.id}`, ok: "Appoint", fields: [
      { name: "machine", label: "Machine", value: first.machine, choices: resumers.map((x) => ({ value: x.machine, label: x.online ? x.machine : `${x.machine} (offline: starts when it's back)` })) },
      { name: "agent", label: "Agent", value: first.agent, choices: Object.keys(APPOINT_MODES).map((x) => ({ value: x, label: x })) },
      { name: "cwd", label: "Folder it works in", value: first.cwd, required: true, pattern: "/.*", title: "A full path on that machine, like /Users/me/project", placeholder: "/Users/me/project",
        suggest: [...new Set(places.map((p) => p.cwd))], hint: first.why ? `Suggested: ${esc(first.why)}.` : "" },
      { name: "permissions", label: "What it may do, with nobody watching", value: first.permissions || APPOINT_MODES[first.agent][0][0],
        choices: ({ agent }) => APPOINT_MODES[agent].map(([value, label]) => ({ value, label })) }],
    body: `<p>A new agent session starts now${g.steward ? "," : " and"} reads up on the goal${g.steward ? ` and takes over from the ${esc(g.steward.agent)} session on ${esc(g.steward.machine)}` : ""}. After that it's woken when you agree to the ${g.kind === "standard" ? "check" : "proof, when the proof has run"}, and with your comments.</p>` });
  if (!v) return;
  return goalAct(() => api("POST", `/api/goals/${g.id}/steward/appoint`, v), "Appointed");
}

// What a proof that waits to be agreed on changed, as diffs against the version last agreed on (or else the one
// proposed before it), so a change is read on its own and not hunted for in the whole proof.
const PROOF_PARTS = { success: "What success looks like", command: "Command", cwd: "Directory", machine: "Runs on", timeout: "Gives up after (seconds)", judged: "You judge the result", start: "What the sessions it starts may do" };
function diffHtml(diff) {
  return `<pre class="diff">${diff.split("\n").map((line, i) =>
    line.startsWith("@@") ? (i === 0 && /^@@ -1[ ,]/.test(line) ? "" : `<span class="hunk">${esc(line)}</span>`)
    : `<span class="${line[0] === "+" ? "add" : line[0] === "-" ? "del" : ""}">${esc(line) || " "}</span>`).join("")}</pre>`;
}
function proofChangesHtml(p) {
  const c = p.changes;
  if (!c) return "";
  const since = c.since.agreed ? `the version ${esc(c.since.agreed.by)} agreed to <span title="${esc(fullTime(c.since.agreed.at))}">${ago(c.since.agreed.at)}</span>`
    : `the version before it, proposed <span title="${esc(fullTime(c.since.proposed_at))}">${ago(c.since.proposed_at)}</span>`;
  if (!c.parts.length) return `<p class="section-note proof-changes">Nothing differs from ${since}.</p>`;
  return `<details class="proof-changes" open><summary><strong>What changed</strong> <span class="muted" title="${esc(c.since.hash)}">· since ${since} · sha256 ${esc(c.since.hash.slice(0, 12))}</span></summary>
    ${c.parts.map((part) => {
      if (part.what.startsWith("visual ")) {
        const name = `<code>${esc(part.what.slice(7))}</code>`;
        if (part.change !== "changed") return `<div class="proof-change"><div class="pc-what">${name} <span class="muted">· ${part.change === "added" ? "new" : "removed: no longer part of the proof"}</span></div>
          <div class="visuals">${visualHtml(part.visual)}</div></div>`;
        return `<div class="proof-change"><div class="pc-what">${name}</div>
          <div class="compare"><div><h3>Before</h3>${visualHtml(part.was)}</div><div><h3>Now</h3>${visualHtml(part.now)}</div></div></div>`;
      }
      const script = part.what.startsWith("script ") ? part.what.slice(7) : null;
      const name = script != null ? `<code>${esc(script)}</code>` : PROOF_PARTS[part.what];
      return `<div class="proof-change"><div class="pc-what">${name}${part.change === "changed" ? "" : ` <span class="muted">· ${part.change === "added" ? "new: read it below" : "removed: no longer part of the proof"}</span>`}</div>
        ${part.diff != null ? diffHtml(part.diff) : ""}</div>`;
    }).join("")}</details>`;
}

// A visual of a proof or a decision (an image or HTML page an agent made); `of` is whose ("goals/G-3",
// "decisions/D-5"). Its bytes are fetched with the token and put in place by hydrateVisuals; HTML only ever runs
// in a sandboxed frame, so it can't act as you. `inline` is one placed in markdown, inside a paragraph.
function visualHtml(v, of = `goals/${S.goal?.id}`, inline = false) {
  const label = v.caption || v.path;
  const [box, frame, cap] = inline ? ["span", "span", "span"] : ["figure", "div", "figcaption"];
  return `<${box} class="visual${inline ? " md-visual" : ""}" data-visual="${esc(v.sha256)}" data-type="${esc(v.content_type)}">
    <${frame} class="v-frame" role="button" tabindex="0" data-action="visual-open" data-of="${esc(of)}" data-sha="${esc(v.sha256)}" data-type="${esc(v.content_type)}" data-label="${esc(label)}" title="Open it larger" aria-label="Open ${esc(label)} larger"></${frame}>
    <${cap} class="v-cap">${v.caption ? `${esc(v.caption)} <span class="muted">· ${esc(v.path)}</span>` : `<code>${esc(v.path)}</code>`}</${cap}></${box}>`;
}

const visualFiles = new Map();  // sha256 -> Promise<{type, url, text}>
function visualFile(sha, of) {
  if (!visualFiles.has(sha)) visualFiles.set(sha, (async () => {
    const [kind, id] = of.split("/");
    const res = await fetch(`/api/${kind}/${encodeURIComponent(id)}/files/${sha}`, { headers: S.token ? { Authorization: "Bearer " + S.token } : {} });
    if (!res.ok) throw new Error(res.statusText);
    const blob = await res.blob();
    return blob.type.startsWith("text/html") ? { html: await blob.text() } : { url: URL.createObjectURL(blob) };
  })().catch((e) => { visualFiles.delete(sha); throw e; }));
  return visualFiles.get(sha);
}

// An agent's HTML page, in a frame with an opaque origin (no allow-same-origin: it can't reach the token or this
// page) and nothing to load from elsewhere, so what was agreed on looks the same later.
const VISUAL_CSP = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; font-src data:">`;
function visualMedia(f, label) {
  if (f.url) return `<img class="v-media" src="${f.url}" alt="${esc(label)}">`;
  const doc = f.html.match(/^\s*<!doctype[^>]*>/i) ? f.html.replace(/^\s*<!doctype[^>]*>/i, (m) => m + VISUAL_CSP) : VISUAL_CSP + f.html;
  return `<iframe class="v-media" sandbox="allow-scripts" srcdoc="${esc(doc)}" title="${esc(label)}" loading="lazy"></iframe>`;
}
function hydrateVisuals(root) {
  root.querySelectorAll(".visual .v-frame:empty").forEach(async (el) => {
    try { el.innerHTML = visualMedia(await visualFile(el.dataset.sha, el.dataset.of), el.dataset.label); }
    catch { el.innerHTML = `<span class="muted">Couldn't load it</span>`; }
  });
  root.querySelectorAll("img[data-file]:not([src])").forEach(async (el) => {
    try { el.src = (await visualFile(el.dataset.file, el.dataset.of)).url; } catch { el.remove(); }
  });
}
document.addEventListener("keydown", (e) => {
  if ((e.key === "Enter" || e.key === " ") && e.target.matches?.(".v-frame")) { e.preventDefault(); openVisual(e.target); }
});
async function openVisual(a) {
  const { sha, of, type, label } = a.dataset, html = type === "text/html";
  const dlg = document.createElement("dialog");
  dlg.className = "dialog viewer";
  dlg.setAttribute("aria-label", label);
  dlg.innerHTML = `<div class="viewer-head"><strong>${esc(label)}</strong><span class="spacer"></span>
    ${html ? `<div class="seg" role="group" aria-label="Width">${[["", "Fit"], ["1280", "Desktop"], ["768", "Tablet"], ["390", "Phone"]].map(([w, n]) =>
      `<button type="button" class="${w ? "" : "on"}" data-w="${w}" aria-pressed="${!w}">${n}</button>`).join("")}</div>` : ""}
    <button class="icon-btn" data-close aria-label="Close">${icon("x", 16)}</button></div><div class="viewer-body"></div>`;
  document.body.append(dlg);
  dlg.querySelector("[data-close]").onclick = () => dlg.close();
  dlg.addEventListener("close", () => dlg.remove());
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
  dlg.querySelectorAll("[data-w]").forEach((b) => b.onclick = () => {
    dlg.querySelectorAll("[data-w]").forEach((x) => { x.setAttribute("aria-pressed", x === b); x.classList.toggle("on", x === b); });
    dlg.querySelector(".v-media").style.width = b.dataset.w ? `${b.dataset.w}px` : "";
  });
  dlg.showModal();
  try { dlg.querySelector(".viewer-body").innerHTML = visualMedia(await visualFile(sha, of), label); }
  catch { dlg.querySelector(".viewer-body").innerHTML = `<p class="muted">Couldn't load it.</p>`; }
}

// A judged proof's result next to what was agreed on: what its command (or, without one, the agent) showed.
function resultHtml(p, run) {
  if (!p.judged) return "";
  const ran = run?.ran?.detail, shown = ran ? ran.visuals || [] : p.awaiting_verdict ? p.ready?.visuals || [] : null;
  if (!shown) return "";
  const output = ran?.output_tail ? `<details><summary>Output</summary><pre class="small">${esc(ran.output_tail)}</pre></details>` : "";
  const body = `<div class="compare"><div><h3>Agreed on</h3>${p.visuals.length ? `<div class="visuals">${p.visuals.map((v) => visualHtml(v)).join("")}</div>` : `<div class="context">${md(p.success)}</div>`}</div>
    <div><h3>Result</h3>${shown.length ? `<div class="visuals">${shown.map((v) => visualHtml(v)).join("")}</div>` : `<p class="section-note">No pictures of it: look at the real thing${ran?.note ? `. The agent says: “${esc(ran.note)}”` : ""}.</p>`}${output}</div></div>`;
  return p.awaiting_verdict ? body : `<details class="result"><summary>The result you judged</summary>${body}</details>`;
}

// How the goal is proved achieved: what was agreed on and where it stands. Once you've agreed and the agent flagged the
// goal ready, it runs by itself. Only a run that never reported back is yours to ask for again.
function proofHtml(g) {
  if (g.kind === "standard") return standardHtml(g);
  const p = g.proof;
  if (!p) return g.status === "active" ? `<section class="block"><div class="block-head"><h2>Proof</h2></div>
    <p class="section-note">No way to prove it's achieved yet. An agent proposes a command and what success looks like with <code>decide goal proof ${esc(g.id)} --command … --success …</code>, and you agree on it here.</p></section>` : "";
  const rs = S.goalResumer || {};
  // A run of an earlier version says nothing about this one.
  const run = p.run && p.run.hash === p.hash ? p.run : null;
  const last = [...S.goalEvents].reverse().find((e) => e.type === "proof.proposed" || e.type === "proof.changed");
  const offline = rs.online ? "" : ` The resumer on ${esc(p.machine)} is offline, so it runs when that's back.`;
  const verdict = run?.detail.judged ? run.detail : null;  // your verdict on its latest result
  const flagged = p.ready ? `${esc(p.ready.by)} flagged it as achieved ${ago(p.ready.at)}${p.ready.note ? `: “${esc(p.ready.note)}”.` : "."}` : "";
  let cls = "", ic = "shield", title, text, action = "";
  if (p.awaiting_verdict) {
    cls = "waiting"; ic = "eye"; title = "Your verdict";
    text = run?.status === "ran" && p.command ? `<code>${esc(p.command)}</code> passed ${ago(run.since)}. Compare the result with what you agreed on: it's achieved when you say so.`
      : `${esc(p.ready.by)} says it's done ${ago(p.ready.at)}${p.ready.note ? `: “${esc(p.ready.note)}”` : ""}. Compare what it shows with what you agreed on: it's achieved when you say so.`;
    action = `<button class="btn small primary" data-action="proof-pass">${icon("check", 14)}Pass</button><button class="btn small" data-action="proof-fail">${icon("ban", 14)}Fail</button>`;
  } else if (p.wrong_proof) {
    cls = "bad"; ic = "pencil"; title = "The proof has to change";
    text = `You said ${ago(run.since)} that what was agreed on isn't what you want: “${esc(verdict.reason)}”. The agent proposes it anew, and you agree on that.`;
    action = `<button class="btn small" data-action="proof-agree">${icon("check", 14)}Agree as it is</button>`;
  } else if (p.busy) {
    ic = "play";
    if (run.status === "requested") { title = rs.online ? "Starting the proof…" : "Waiting to run the proof"; text = `${flagged}${rs.online ? ` ${esc(p.machine)} is about to run it.` : offline}`; cls = rs.online ? "" : "warn"; }
    else { title = "Proving…"; text = `Running on ${esc(p.machine)} since ${ago(run.since)}.`; }
  } else if (!p.agreed) {
    cls = "waiting"; title = "Agree on what success looks like";
    text = last?.data.was_agreed ? `${esc(p.proposed_by)} changed it after you agreed (${esc(last.data.changed.join(", "))}). Read what changed: it can't run before you agree${p.ready && p.command ? ", and then runs at once" : ""}.`
      : `${esc(p.proposed_by)} proposed this ${ago(p.proposed_at)}. Read it, then agree: it can't run before you do${p.ready && p.command ? ", and then runs at once" : ""}.`;
    action = `<button class="btn small primary" data-action="proof-agree">${icon("check", 14)}Agree</button>`;
  } else if (run?.status === "passed") {
    cls = "ok"; ic = "check-circle"; title = "Proved";
    text = verdict ? `You passed it ${ago(run.since)}${verdict.reason ? `: “${esc(verdict.reason)}”` : "."}`
      : `Passed ${ago(run.since)}${run.detail.duration_s != null ? ` in ${run.detail.duration_s}s` : ""}.`;
  } else if (!p.ready) {
    if (run?.status === "failed") { cls = "bad"; ic = "ban"; title = "Proof failed"; text = `${ago(run.since)}: ${verdict ? `you failed it: “${esc(verdict.reason)}”` : esc(run.detail.error || `exit ${run.detail.exit_code}`)}. ${p.command ? "It runs again" : "You judge it again"} when the agent flags the goal as achieved again.`; }
    else if (run) { cls = "warn"; ic = "help"; title = "No answer"; text = `Started ${ago(run.since)}, and ${esc(p.machine)} never reported back.`; }
    else { title = "Agreed"; text = `By ${esc(p.agreed.by)} ${ago(p.agreed.at)}. ${p.command ? "It runs by itself" : "You judge the result"} when the agent flags the goal as achieved.`; }
  } else {
    if (g.status === "active") { cls = "warn"; ic = "help"; }
    title = run ? "No answer" : "Not run yet";
    text = run ? `Started ${ago(run.since)}, and ${esc(p.machine)} never reported back.` : flagged;
    if (g.status === "active" && p.command) action = `<button class="btn small primary" data-action="proof-run">${icon("play", 14)}${run ? "Run again" : "Run it"}</button>`;
  }
  const online = resumerState(rs, "resumer ");
  return `<section class="block proof"><div class="block-head"><h2>Proof</h2><span class="count" title="${esc(p.hash)}: identifies exactly what was agreed on">sha256 ${esc(p.hash.slice(0, 12))}</span><span class="spacer"></span>
      <button class="btn small ghost danger" data-action="proof-remove" ${p.busy && run.status === "started" ? "disabled" : ""}>Remove</button></div>
    <div class="callout ${cls}" style="margin-top:0">${icon(ic, 18)}
      <div class="callout-main"><div><strong class="c-title">${title}</strong> <span class="muted">· ${text}</span></div>
        ${!run?.ran && run?.detail.output_tail ? `<details ${run.status === "failed" ? "open" : ""}><summary>Output</summary><pre class="small">${esc(run.detail.output_tail)}</pre></details>` : ""}</div>
      <div class="callout-actions">${action}</div></div>
    ${resultHtml(p, run)}
    ${p.wrong_proof ? "" : proofChangesHtml(p)}
    ${p.visuals.length && !p.awaiting_verdict ? `<div class="visuals" aria-label="What success looks like">${p.visuals.map((v) => visualHtml(v)).join("")}</div>` : ""}
    <div class="context">${md(p.success)}</div>
    <dl class="kv">
      ${p.judged ? `<dt>Verdict</dt><dd>Yours: you look at the result${p.command ? " once the command passes" : " the agent shows"}, and pass or fail it</dd>` : ""}
      <dt>Command</dt><dd>${p.command ? `<code>${esc(p.command)}</code>` : `none`}</dd>
      <dt>Runs on</dt><dd>${esc(p.machine)} · ${online}</dd>
      ${p.cwd ? `<dt>Directory</dt><dd><code>${esc(p.cwd.replace(/^\/(Users|home)\/[^/]+/, "~"))}</code></dd>` : ""}
      <dt>Gives up after</dt><dd>${p.timeout >= 120 ? `${Math.round(p.timeout / 60)} minutes` : `${p.timeout} seconds`}</dd>
      <dt>Agreed</dt><dd>${p.agreed ? `by ${esc(p.agreed.by)} ${ago(p.agreed.at)}` : "not yet"}</dd></dl>
    ${p.scripts.map((f) => `<details class="proof-script"><summary><code>${esc(f.path)}</code> <span class="muted">· sha256 ${esc(f.sha256.slice(0, 12))} · only runs while unchanged</span></summary><pre>${esc(f.content)}</pre></details>`).join("")}
  </section>`;
}

// What a standard's sessions got beyond what was agreed to (`proof.start_widened`), in words.
const START_PARTS = { sessions: "it started none", agent: "another agent", machine: "another machine", cwd: "another directory", add_dirs: "more directories", permissions: "wider permissions", allow: "more allowed tools", instructions: "other instructions", between: "more hours to start in" };

// What a session a standard starts is told to do: Decisions' usual steps, or the standard's own instructions.
function startToldHtml(start) {
  return start.instructions
    ? `<details class="proof-script"><summary>to follow the standard's own instructions <span class="muted">· in place of an outcome for each incident and its proof · agreed to with the check</span></summary><pre>${esc(start.instructions)}</pre></details>`
    : "to create an outcome for the incident, propose its proof and do the work";
}

// A standard's check: what holding means, the condition its latest check found, and what was started for it.
// Nobody asks for it: the resumer on its machine runs it every interval, and only a change of condition is logged.
function standardHtml(g) {
  const p = g.proof, s = g.standard;
  const check = s.check;
  // A pause outlasts changes to the check, so it shows, and can be ended, whatever the state of the check.
  const lastFound = s.condition === "unchecked" ? "" : ` Its last check${check ? `, ${ago(check.at)},` : ""} found it ${CONDITION[s.condition][0].toLowerCase()}.`;
  const pausedText = s.paused && `Until ${esc(whenWords(s.paused.until))} (in ${until(s.paused.until)}), by ${esc(s.paused.by)}${s.paused.asked_by ? `, as ${esc(s.paused.asked_by)} asked` : ""}: ${esc(s.paused.reason)}. It isn't checked and starts no sessions until then, so nothing says whether it holds.${lastFound} When the pause ends ${p?.agreed ? "it's checked at once" : "it's checked once its check is agreed on"}.`;
  const pauseButtons = `<button class="btn small ghost" data-action="pause" title="Give the pause another end">${icon("clock", 14)}Change</button><button class="btn small" data-action="unpause" title="End the pause now">${icon("play", 14)}End pause</button>`;
  const pausedHtml = s.paused && !p?.agreed ? `<div class="callout waiting">${icon("clock", 18)}
      <div class="callout-main"><div><strong class="c-title">Paused</strong> <span class="muted">· ${pausedText}</span></div></div>
      <div class="callout-actions">${pauseButtons}</div></div>` : "";
  // Agreeing to a pause takes a check that's agreed on, or a pause already in effect.
  const askedHtml = s.pause_asked ? `<div class="callout waiting">${icon("clock", 18)}
      <div class="callout-main"><div><strong class="c-title">${s.paused ? "Pause it until another time?" : "Pause it?"}</strong> <span class="muted">· ${esc(s.pause_asked.by)} asks to pause it until ${esc(whenWords(s.pause_asked.until))} (in ${until(s.pause_asked.until)}): ${esc(s.pause_asked.reason)}. ${s.paused || p?.agreed ? "Until then it wouldn't be checked, and a breach would go unseen." : "There's nothing to pause until its check is agreed on."} Without your answer by then, ${s.paused ? "the pause ends when it was to" : "there's no pause"}.</span></div></div>
      <div class="callout-actions"><button class="btn small ghost" data-action="pause-decline">Decline</button>${s.paused || p?.agreed ? `<button class="btn small primary" data-action="pause-agree">${icon("check", 14)}Agree</button>` : ""}</div></div>` : "";
  if (!p) return g.status === "active" ? `<section class="block"><div class="block-head"><h2>Check</h2></div>
    ${pausedHtml}${askedHtml}
    <p class="section-note">Nothing checks it yet. An agent proposes a check with <code>decide goal proof ${esc(g.id)} --command … --success … --every 1d</code>: a command that exits 0 while it holds, 3 for a notice (it holds, but something should happen), anything else when it's breached. You agree on it here.</p></section>` : "";
  const rs = S.goalResumer || {};
  const last = [...S.goalEvents].reverse().find((e) => e.type === "proof.proposed" || e.type === "proof.changed");
  const changed = s.changed?.data || {}, st = s.start;
  let cls, ic, title, text, action = "";
  if (!p.agreed) {
    cls = "waiting"; ic = "shield"; title = "Agree on what holding means";
    text = p.start_widened.length ? `${esc(p.proposed_by)} gave the sessions it starts ${p.start_widened.join() === "instructions" ? "other instructions than" : "more than"} you agreed to (${esc(p.start_widened.map((k) => START_PARTS[k]).join(", "))}). Nobody watches those sessions. Read what changed: it isn't checked, and starts none, until you agree.`
      : last?.data.was_agreed ? `${esc(p.proposed_by)} changed it after you agreed (${esc(last.data.changed.join(", "))}). Read what changed: it isn't checked until you agree.`
      : `${esc(p.proposed_by)} proposed this ${ago(p.proposed_at)}. Read it, then agree: it isn't checked until you do.`;
    action = `<button class="btn small primary" data-action="proof-agree">${icon("check", 14)}Agree</button>`;
  } else if (g.status !== "active") {
    cls = ""; ic = "ban"; title = "No longer checked";
    text = `It was ${CONDITION[s.condition][0].toLowerCase()} when it was retired${s.since ? `, since ${ago(s.since)}` : ""}.`;
  } else if (s.paused) {
    [title, ic, cls] = CONDITION.paused;
    text = pausedText;
    action = pauseButtons;
  } else {
    [title, ic, cls] = CONDITION[s.condition];
    action = `<button class="btn small ghost" data-action="pause" title="For maintenance or a known cause: it isn't checked, and starts no sessions, for a time you set">${icon("clock", 14)}Pause</button>`;
    const from = changed.from && changed.from !== "unchecked" && changed.checks ? `, after ${changed.checks} check${changed.checks === 1 ? "" : "s"} ${CONDITION[changed.from][0].toLowerCase()}` : "";
    text = (s.since ? `Since ${ago(s.since)}${from}.` : `Agreed ${ago(p.agreed.at)}; the first check runs soon.`)
      + (s.condition === "unchecked" && (changed.error || changed.reason) ? ` ${esc(changed.error || changed.reason)}.` : "")
      + (s.condition === "breached" && changed.error ? ` The check couldn't run, so nothing says it holds: ${esc(changed.error)}.` : "");
    if (check) text += ` Last checked ${ago(check.at)}${check.checks > 1 ? `, ${check.checks} checks in a row` : ""}.`;
    if (s.overdue && !changed.overdue) { if (s.condition !== "breached") cls = "warn"; text += ` No check for longer than ${everyWords(p.every).replace("every ", "a ")}: is the resumer on ${esc(p.machine)} running?`; }
  }
  const nth = st.attempt > 1 ? `, the ${st.attempt}${["th", "st", "nd", "rd"][st.attempt % 10 < 4 && (st.attempt % 100 < 11 || st.attempt % 100 > 13) ? st.attempt % 10 : 0]} for this change` : "";
  // The session is over and it's still in that condition: who, if anybody, is on it now.
  const startNext = () => st.held?.by === "decision" ? `No other starts while ${refChip(st.held.id)} is open.`
    : st.held?.by === "outcome" ? `No other starts while the proof of ${refChip(st.held.id)} waits for you or its session.`
    : st.held?.by === "limit" ? `<strong>Nobody is on it:</strong> ${st.held.starts} sessions in a row achieved no outcome toward it, so no more are started until one is achieved, its condition changes, or what it starts is set anew.`
    : st.next_at ? `The next starts ${until(st.next_at) === "now" ? "now" : `in ${until(st.next_at)}`}.`
    : `<strong>Nobody is on it:</strong> no other starts while it stays ${esc(s.condition)}, unless its check says to start again (<code>decide goal proof ${esc(g.id)} --start-again 6h</code>).`;
  const startText = { started: () => `Started a ${esc(st.agent || "")} session for it ${ago(st.at)}${st.session_id ? ` (<code>${esc(st.session_id.slice(0, 8))}</code>)` : ""}${nth}.`,
    ended: () => `The ${esc(st.agent || "")} session started for it ${ago(st.at)}${st.session_id ? ` (<code>${esc(st.session_id.slice(0, 8))}</code>)` : ""}${nth} ${st.ended.lost ? "is gone" : `ended ${ago(st.ended.at)}${st.ended.exit_code ? ` (exit ${esc(st.ended.exit_code)})` : ""}`}, and it's still ${esc(s.condition)}. ${startNext()}`,
    busy: () => `No new session: ${refChip(st.outcome)} from the last time is still active.`,
    due: () => st.waits ? `A session starts on ${esc(st.machine)} at ${esc(new Date(st.waits.until).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }))} (in ${until(st.waits.until)})${nth}: its sessions start only between ${esc(st.waits.between.join(" and "))} there.`
      : `A session starts on ${esc(st.machine)} at the resumer's next heartbeat${st.attempt > 1 ? `${nth}: it's still ${esc(s.condition)}` : ""}.`,
    failed: () => `Couldn't start a session: ${esc(st.error || "")}. ${startNext()}` }[st.status]?.();
  if (startText) text += ` ${startText}`;
  const online = resumerState(rs, "resumer ");
  const output = changed.output_tail && s.condition !== "holding" ? changed.output_tail : check?.output_tail && s.condition !== "holding" ? check.output_tail : "";
  return `<section class="block proof"><div class="block-head"><h2>Check</h2><span class="count" title="${esc(p.hash)}: identifies exactly what was agreed on">sha256 ${esc(p.hash.slice(0, 12))}</span><span class="spacer"></span>
      <button class="btn small ghost danger" data-action="proof-remove">Remove</button></div>
    <div class="callout ${cls}" style="margin-top:0">${icon(ic, 18)}
      <div class="callout-main"><div><strong class="c-title">${title}</strong> <span class="muted">· ${text}</span></div>
        ${output ? `<details ${s.condition === "breached" ? "open" : ""}><summary>Output</summary><pre class="small">${esc(output)}</pre></details>` : ""}</div>
      <div class="callout-actions">${action}</div></div>
    ${pausedHtml}${askedHtml}
    ${proofChangesHtml(p)}
    ${p.visuals.length ? `<div class="visuals" aria-label="What holding looks like">${p.visuals.map((v) => visualHtml(v)).join("")}</div>` : ""}
    <div class="context">${md(p.success)}</div>
    <dl class="kv">
      <dt>Command</dt><dd><code>${esc(p.command)}</code> · exit 0 holds, 3 is a notice, anything else a breach</dd>
      <dt>Runs</dt><dd>${everyWords(p.every)} on ${esc(p.machine)} · ${online}</dd>
      ${p.cwd ? `<dt>Directory</dt><dd><code>${esc(p.cwd.replace(/^\/(Users|home)\/[^/]+/, "~"))}</code></dd>` : ""}
      <dt>Starts</dt><dd>${p.start ? `a fresh ${esc(p.start.agent)} session on ${esc(p.start.machine)} when it's ${esc(p.start.on.join(" or "))}${p.start.again ? `, and another ${everyWords(p.start.again).replace("every ", "").replace(/^(\D)/, "a $1").replace(/^a hour/, "an hour")} after one ended while it stays so` : ", once for each change"}${p.start.between ? ` · only between ${esc(p.start.between.join(" and "))}, ${esc(p.start.machine)}'s time: one that's due outside those hours waits for them` : ""}` : "no sessions: its changes are only logged"}</dd>
      ${p.start ? `<dt>It may use</dt><dd>${leashHtml(p.start)}</dd>${p.start.cwd ? `<dt>It works in</dt><dd><code>${esc(p.start.cwd.replace(/^\/(Users|home)\/[^/]+/, "~"))}</code></dd>` : ""}
      <dt>It's told</dt><dd>${startToldHtml(p.start)}</dd>` : ""}
      <dt>Gives up after</dt><dd>${p.timeout >= 120 ? `${Math.round(p.timeout / 60)} minutes` : `${p.timeout} seconds`}</dd>
      <dt>Agreed</dt><dd>${p.agreed ? `by ${esc(p.agreed.by)} ${ago(p.agreed.at)}` : "not yet"}</dd></dl>
    ${p.scripts.map((f) => `<details class="proof-script"><summary><code>${esc(f.path)}</code> <span class="muted">· sha256 ${esc(f.sha256.slice(0, 12))} · only runs while unchanged</span></summary><pre>${esc(f.content)}</pre></details>`).join("")}
  </section>`;
}

// A goal's decisions: open ones, then the settled ones, folded once there are enough of them to bury the open ones.
function goalDecisionsHtml(ds, row) {
  const open = ds.filter((d) => d.status === "open"), settled = ds.filter((d) => d.status !== "open");
  if (ds.length <= 8 || !settled.length) return ds.map(row).join("");
  return open.map(row).join("") + `<details class="settled-fold"><summary>${esc(settledText(settled))}</summary>${settled.map(row).join("")}</details>`;
}

function renderGoal() {
  const g = S.goal;
  const main = $("#main");
  const scroll = main.scrollTop;
  const sep = `<span class="sep" aria-hidden="true">·</span>`;
  const active = g.status === "active";
  const head = S.editingGoal ? `<form class="edit-form" id="goal-form">
      <label class="lf">Title<input class="input" name="title" value="${esc(g.title)}" style="font-size:16px;font-weight:600;height:40px"></label>
      <label class="lf">Description <span style="font-weight:400">(markdown: what success looks like, and why it matters)</span><textarea class="input" name="description">${esc(g.description)}</textarea></label>
      <div class="form-row"><button class="btn primary">Save</button><button type="button" class="btn ghost" data-action="cancel-goal-edit">Cancel</button></div></form>`
    : `<div class="d-head">
      <div class="d-top"><h1 class="d-title">${esc(g.title)}</h1>
      <div class="d-actions">
        <button class="btn small ghost" data-action="edit-goal">${icon("pencil", 14)}Edit</button>
        ${active && g.kind === "standard" ? `<button class="btn small ghost danger" data-action="goal-status" data-status="retired" title="Stop keeping it: it isn't checked any more">${icon("ban", 14)}Retire</button>`
          : active ? `<button class="btn small ghost" data-action="goal-status" data-status="achieved" title="It's done">${icon("check", 14)}Achieved</button>
          <button class="btn small ghost danger" data-action="goal-status" data-status="abandoned" title="Stop pursuing it">${icon("ban", 14)}Abandon</button>` : ""}
      </div></div>
        <div class="d-sub"><button class="chip id" data-action="copy-goal-ref" title="Copy a markdown link">${esc(g.id)}${icon("copy", 12)}</button>
          <span class="chip status ${esc(g.status)}">${goalIcon(g.standard ? { ...g, condition: g.standard.condition } : g, 12)}${esc(g.status)}</span>${g.standard ? `<span class="chip kind" title="A condition kept holding, checked on a schedule, until it's retired">standard${active ? ` · ${CONDITION[condOf({ ...g, condition: g.standard.condition })][0].toLowerCase()}` : ""}</span>` : ""}${spaceChip(g)}
          <span title="${esc(fullTime(g.created_at))}">created ${ago(g.created_at)}</span>
          ${tagsHtml("goal", g.tags, "Topics like business, product or tech: the map filters on them, and decisions toward it share them")}</div>
        ${issuesHtml("goal", g)}</div>
    ${g.description ? `<div class="context">${md(g.description)}</div>` : ""}`;
  const row = (id, title, status, effect, remove, glyph) => `<div class="dep"><a href="/${id.startsWith("G") ? "g" : "d"}/${esc(id)}" data-nav class="dep-title">${glyph}<span class="dep-id">${esc(id)}</span><span class="dep-name">${esc(title)}</span></a>
      <span class="dep-effect ${effect[0]}">${esc(effect[1])}</span>${remove || ""}</div>`;
  const x = (action, id, what) => `<button class="icon-btn" data-action="${action}" data-id="${esc(id)}" title="${esc(what)}" aria-label="${esc(what)}">${icon("x", 14)}</button>`;
  const goalEffect = (s) => [s.status === "achieved" ? "ok" : "", GOAL_STATUS[s.status]];
  const decisionEffect = (d) => [d.status === "resolved" ? "ok" : d.status === "open" && !d.waiting_on.length ? "warn" : "", outcomeWords(d)];
  main.innerHTML = `<div class="page">
    <nav class="crumbs" aria-label="Breadcrumb"><a href="/map" data-nav class="muted">Map</a>${icon("chevron", 14)}<span>${esc(g.id)}</span></nav>
    ${head}
    ${goalStatusHtml(g)}
    ${waitsHtml(g)}
    ${asksHtml(g)}
    ${stewardHtml(g)}
    <section class="block" id="goal-listeners">${goalListenersHtml(g)}</section>
    ${proofHtml(g)}
    <div class="cols goal-cols">
      <section class="block"><div class="block-head"><h2>Serves</h2><span class="spacer"></span>
          <button class="btn small ghost" data-action="add-serves">${icon("plus", 14)}Larger goal…</button></div>
        ${g.serves.length ? g.serves.map((s) => row(s.goal, s.title, s.status, goalEffect(s), x("remove-serves", s.goal, `Stop serving ${s.goal}`), goalIcon(s))).join("")
          : `<p class="section-note">A top-level goal: the vision, or something pursued for its own sake.</p>`}
      </section>
      <section class="block"><div class="block-head"><h2>${g.kind === "standard" ? "Toward it" : "Subgoals"}</h2><span class="spacer"></span>
          <button class="btn small ghost" data-action="new-goal" data-serves="${esc(g.id)}">${icon("plus", 14)}New subgoal</button></div>
        ${g.subgoals.length ? g.subgoals.map((s) => row(s.goal, s.title, s.status, goalEffect(s), "", goalIcon(s))).join("")
          : `<p class="section-note">${g.kind === "standard" ? "The outcomes that restore or keep it. A session started for a breach creates one here." : "Break it down into the strategic, product or technical goals it takes."}</p>`}
      </section>
    </div>
    <section class="block"><div class="block-head"><h2>Decisions toward it</h2><span class="count">${g.decisions.length || ""}</span><span class="spacer"></span>
        <button class="btn small ghost" data-action="link-decision">${icon("link", 14)}Link a decision…</button></div>
      ${g.decisions.length ? goalDecisionsHtml(g.decisions, (d) => row(d.decision, d.title, d.status, decisionEffect(d), x("unlink-decision", d.decision, `Unlink ${d.decision}`), statusIcon(d)))
        : `<p class="section-note">None yet. Link an existing one, or have agents pass <code>"goals": ["${esc(g.id)}"]</code> (<code>decide create --goal ${esc(g.id)}</code>) when they ask.</p>`}
    </section>
    ${S.goalGraph.nodes.length > 1 ? `<section class="block"><div class="block-head"><h2>On the map</h2><span class="count">what it serves, and everything working toward it</span><span class="spacer"></span>
        <a class="btn small ghost" href="/map?focus=${esc(g.id)}" data-nav>${icon("map", 14)}Open in the map</a></div>${mapHtml(S.goalGraph, { focus: g.id })}</section>` : ""}
    <section class="block"><div class="block-head"><h2>Activity</h2><span class="count">${S.goalEvents.length} event${S.goalEvents.length === 1 ? "" : "s"} · tamper-evident</span></div>
      ${composerHtml("goal", g.steward ? "" : `<p class="section-note">This goal has no steward, so only an agent waiting on it live hears what you send now. ${g.status === "active" ? "One you appoint later" : "A session that takes it on later"} reads it.</p>`)}
      <ul class="timeline">${[...S.goalEvents].reverse().map((e) => `<li>
        <span class="ic ${goalEventTone(e)}">${icon(goalEventIcon(e), 14)}</span>
        <div class="ev"><span class="who">${esc(e.actor)}</span> <span class="what">${goalEventText(e)}</span><span class="when" title="${esc(fullTime(e.ts))}">${ago(e.ts)}</span>
          <details><summary>Technical details</summary><div class="tech">#${e.seq} · ${esc(e.type)} · hash ${esc(e.hash.slice(0, 16))}…</div><pre>${esc(JSON.stringify(e.data, null, 2))}</pre></details></div></li>`).join("")}</ul></section>
  </div>`;
  main.scrollTop = scroll;
  bindMaps();
  hydrateVisuals(main);
  const form = $("#goal-form");
  if (form) {
    form.querySelector("input").focus();
    form.onsubmit = async (e) => {
      e.preventDefault();
      const f = new FormData(form);
      if (await goalAct(() => api("PATCH", `/api/goals/${g.id}`, { title: f.get("title"), description: f.get("description") }), "Saved")) {
        S.editingGoal = false; renderGoal();
      }
    };
  }
  bindTagInput("goal");
  bindComments(`/api/goals/${g.id}`, goalAct);
}

// Like act(), for goals: true once the server confirmed it.
function answerAsk(id, answer, note) {
  S.allowing.delete(id);
  return (S.d ? act : goalAct)(() => api("POST", `/api/permissions/${encodeURIComponent(id)}/${answer}`, { note }), answer === "allow" ? "Allowed" : "Declined");
}

async function goalAct(fn, okMsg) {
  try {
    await fn();
    await loadList();
    if (S.goal) await loadGoal(S.goal.id);
    if (okMsg) toast(okMsg);
    return true;
  } catch (e) { fail(e); return false; }
}

// Toward: the goals a decision is a step toward, shown under its title.
function towardHtml(d) {
  if (!d.goals?.length) return "";
  return `<div class="toward">${icon("target", 14)}<span>Toward</span>
    ${d.goals.map((g) => `<span class="chip goal ${esc(g.status)}"><a href="/g/${esc(g.goal)}" data-nav title="${esc(GOAL_STATUS[g.status])} goal">${esc(g.goal)} · ${esc(g.title)}</a>
      <button class="chip-x" data-action="remove-goal" data-id="${esc(g.goal)}" aria-label="Unlink from ${esc(g.goal)}" title="Unlink">${icon("x", 12)}</button></span>`).join("")}
    <button class="btn small ghost" data-action="add-goal">${icon("plus", 14)}Goal</button>
    <a class="btn small ghost" href="/map?focus=${esc(d.id)}" data-nav>${icon("map", 14)}Trace on the map</a></div>`;
}

// Where a decision or goal is being acted on: links to issues in Linear, Jira, GitHub… Only links for now.
// Always shown, at any status, as the one place to add and remove them.
function issuesHtml(kind, x) {
  return `<div class="toward">${icon("ticket", 14)}<span>${x.issues.length ? "Acted on in" : "Not tracked in an issue"}</span>
    ${x.issues.map((i) => `<span class="chip issue"><a href="${esc(i.url)}" target="_blank" rel="noopener" title="${esc(i.url)}">${esc(i.key)}${icon("external", 12)}</a>
      <button class="chip-x" data-action="remove-issue" data-kind="${kind}" data-url="${esc(i.url)}" aria-label="Unlink ${esc(i.key)}" title="Unlink">${icon("x", 12)}</button></span>`).join("")}
    <button class="btn small ghost" data-action="add-issue" data-kind="${kind}" title="Link the issue where it's being acted on, in Linear, Jira, GitHub or any tracker">${icon("plus", 14)}Issue</button></div>`;
}

const issued = (kind) => kind === "goal"
  ? { x: S.goal, save: (issues, okMsg) => goalAct(() => api("PATCH", `/api/goals/${S.goal.id}`, { issues }), okMsg) }
  : { x: S.d, save: (issues, okMsg) => act(() => api("PATCH", `/api/decisions/${S.d.id}`, { issues }), okMsg) };

// An open decision whose every goal was abandoned may not be worth deciding.
function goalGoneHtml(d) {
  if (d.status !== "open" || !d.goals?.length || !d.goals.every((g) => g.status === "abandoned")) return "";
  return `<div class="callout warn">${icon("target", 18)}
    <div class="callout-main"><div><strong class="c-title">Its goal was abandoned</strong></div>
      <div class="small">${d.goals.map((g) => `<a href="/g/${esc(g.goal)}" data-nav>${esc(g.goal)}</a> “${esc(g.title)}”`).join(" and ")} ${d.goals.length > 1 ? "are" : "is"} no longer pursued, so this may not need deciding.</div></div>
    <div class="callout-actions"><button class="btn small" data-action="cancel-decision">${icon("ban", 14)}Cancel it</button></div></div>`;
}

async function newGoal(serves) {
  // With all spaces showing there's no saying where a new top-level goal belongs, so ask.
  let space = S.goal?.space || S.space || S.config.space;
  if (!space) space = await ask({ title: "New goal", body: "<p>Which space is it in?</p>", field: "Space",
    choices: S.config.spaces.map((s) => ({ value: s.name, label: s.name })), ok: "Next" });
  if (!space) return;
  const title = await ask({ title: serves ? `New subgoal of ${serves}` : "New goal", body: `<p>${serves ? "A step on the way to it" : "Start with the vision, then the goals that serve it"}. Describe what success looks like on its page.</p>`,
    field: "Goal", placeholder: serves ? "e.g. Onboard a customer in a day" : "e.g. Be the default tool for EU utilities", ok: "Create goal" });
  if (!title) return;
  try {
    // A subgoal starts with its parent's topics (business, tech, …); edit them on its page.
    const tags = serves ? S.goals.find((x) => x.id === serves)?.tags || [] : [];
    const g = await api("POST", "/api/goals", { title, serves: serves ? [serves] : [], tags, space });
    await loadList();
    navigate(`/g/${g.id}`);
  } catch (err) { fail(err); }
}

const setGoals = (d, goals, okMsg) => act(() => api("PATCH", `/api/decisions/${d.id}`, { goals }), okMsg);

// Change the goals of a decision that isn't the open one, starting from what it has now: the sidebar's list only holds
// the newest decisions, and a goal can have older ones.
async function relinkGoals(id, change) {
  const goals = (await api("GET", `/api/decisions/${id}`)).goals.map((g) => g.goal);
  return api("PATCH", `/api/decisions/${id}`, { goals: change(goals) });
}

// ------------------------------------------------------------------ interactions

function visibleIds() { return partition().visible.map((o) => o.id); }

function toggleSelect(id) {
  const d = S.d;
  if (S.selection.has(id)) S.selection.delete(id);
  else {
    if (d.max_select === 1) S.selection.clear();
    else if (d.max_select !== null && S.selection.size >= d.max_select) {
      toast(`You can pick at most ${d.max_select}. Deselect one first.`, { info: true });
      return renderDecision();
    }
    S.selection.add(id);
  }
  renderDecision();
}

// Runs a mutation; true once the server confirmed it. Failures show a persistent error.
async function act(fn, okMsg) {
  try {
    const d = await fn();
    if (d && d.id && d.options) { S.d = d; await loadDecision(d.id, { keepSelection: true }); }
    if (okMsg) toast(okMsg);
    loadList();
    return true;
  } catch (e) { fail(e); return false; }
}

async function exclude(ids, reason, filters) {
  const d = S.d;
  const labels = ids.map((id) => d.options.find((o) => o.id === id)?.label || id);
  if (!await act(() => api("POST", `/api/decisions/${d.id}/exclude`, { option_ids: ids, reason, filters }))) return;
  ids.forEach((id) => S.selection.delete(id));
  renderDecision();
  const actions = !reason && ids.length === 1 ? [{ label: "Add reason", run: () => excludeWithReason(ids[0]) }] : [];
  toast(`Ruled out ${labels.length > 2 ? labels.length + " options" : labels.join(", ")}`, {
    undo: () => act(() => api("POST", `/api/decisions/${d.id}/include`, { option_ids: ids }), "Restored"),
    actions,
  });
}

async function excludeWithReason(id) {
  const d = S.d;
  const label = d.options.find((o) => o.id === id)?.label || id;
  const already = d.options.find((o) => o.id === id)?.excluded;
  const reason = await ask({ title: already ? `Why was ${label} ruled out?` : `Rule out ${label}?`, field: "Why isn't it viable? (recorded in the log)", ok: already ? "Save reason" : "Rule out" });
  if (reason === null) return;
  if (!already) return exclude([id], reason || undefined);
  if (reason) act(() => api("POST", `/api/decisions/${d.id}/exclude`, { option_ids: [id], reason }), "Reason recorded");
}

function bindDecision() {
  const d = S.d;
  const u = ui();
  const main = $("#main");

  main.querySelectorAll("[data-filter]").forEach((el) => {
    el.addEventListener(el.type === "radio" || el.tagName === "SELECT" ? "change" : "input", () => {
      const f = (u.filters[el.dataset.filter] ||= {});
      f[el.dataset.part] = el.value;
      saveUi();
      renderDecision();
    });
  });
  main.querySelectorAll("[data-set]").forEach((el) => el.addEventListener("change", () => {
    const f = (u.filters[el.dataset.set] ||= {});
    const set = new Set(f.set || []);
    el.checked ? set.add(el.value) : set.delete(el.value);
    f.set = [...set]; saveUi(); renderDecision();
  }));
  main.querySelectorAll("details[data-pop]").forEach((el) => el.addEventListener("toggle", () => {
    if (el.open) {
      S.pop = el.dataset.pop;
      main.querySelectorAll("details[data-pop][open]").forEach((o) => o !== el && o.removeAttribute("open"));
      if (!el.contains(document.activeElement) || el.querySelector("summary") === document.activeElement) el.querySelector(narrow.matches ? ".pop-done" : ".pop input")?.focus({ preventScroll: true });  // a field would bring up a phone's keyboard, over the sheet
    } else if (S.pop === el.dataset.pop) S.pop = null;
    syncPopModal();
  }));
  const text = $("#opt-text");
  if (text) text.addEventListener("input", () => { u.text = text.value; saveUi(); renderDecision(); });
  const keep = $("#keep-unknown");
  if (keep) keep.onchange = () => { u.keepUnknown = keep.checked; saveUi(); renderDecision(); };
  main.querySelectorAll("details.omenu").forEach((el) => el.addEventListener("toggle", () => {
    if (!el.open) return;
    document.querySelectorAll("details.omenu[open]").forEach((o) => o !== el && o.removeAttribute("open"));
    placeMenu(el);
    el.querySelector(".menu button")?.focus();
  }));
  main.querySelectorAll("details[data-key]").forEach((el) => el.addEventListener("toggle", () => { u[el.dataset.key] = el.open; saveUi(); }));
  main.querySelectorAll("[data-sort]").forEach((b) => b.onclick = () => {
    const k = b.dataset.sort;
    u.sort = !u.sort || u.sort.key !== k ? { key: k, dir: "asc" } : u.sort.dir === "asc" ? { key: k, dir: "desc" } : null;
    saveUi(); renderDecision();
  });
  const attrForm = $("#attr-form");
  if (attrForm) attrForm.onsubmit = (e) => {
    e.preventDefault();
    const f = new FormData(attrForm);
    const key = f.get("key").trim();
    act(() => api("POST", `/api/decisions/${d.id}/attribute-requests`, { key, description: f.get("description").trim() }), `Asked for “${key}”`);
  };
  bindComments(`/api/decisions/${d.id}`, act);
  const editForm = $("#edit-form");
  if (editForm) {
    editForm.querySelector("input").focus();
    editForm.onsubmit = async (e) => {
      e.preventDefault();
      const f = new FormData(editForm);
      if (await act(() => api("PATCH", `/api/decisions/${d.id}`, { title: f.get("title"), context: f.get("context") }), "Saved")) {
        S.editing = false; renderDecision();
      }
    };
  }
  bindTagInput("decision");
}

// Menus are fixed to the viewport so table scrolling and card overflow can't clip them.
function placeMenu(el) {
  const menu = el.querySelector(".menu"), at = el.querySelector("summary").getBoundingClientRect();
  menu.style.visibility = "hidden";
  menu.style.left = menu.style.top = "0px";
  const h = menu.offsetHeight, w = menu.offsetWidth;
  const below = at.bottom + 4 + h <= innerHeight - 8;
  menu.style.top = `${below ? at.bottom + 4 : Math.max(8, at.top - 4 - h)}px`;
  menu.style.left = `${Math.max(8, Math.min(at.right - w, innerWidth - w - 8))}px`;
  menu.style.visibility = "";
}
addEventListener("scroll", () => document.querySelectorAll("details.omenu[open]").forEach((m) => m.removeAttribute("open")), true);

function bindComments(path, run) {
  const form = $("#comment-form");
  if (!form) return;
  form.onsubmit = async (e) => {
    e.preventDefault();
    const t = new FormData(form).get("text").trim();
    const quiet = e.submitter?.name === "quiet";
    if (t && await run(() => api("POST", `${path}/comments`, { text: t, quiet }), quiet ? "Comment added" : "Sent to the agent")) $("#comment")?.blur();
  };
}

// On phones the open filter is a bottom sheet: everything else is inert until it closes.
let modalInert = [];
function syncPopModal() {
  modalInert.forEach((el) => (el.inert = false));
  modalInert = [];
  syncInert();
  const open = narrow.matches && S.pop && document.querySelector(`details[data-pop="${CSS.escape(S.pop)}"][open]`);
  document.querySelectorAll(".pop[aria-modal]").forEach((p) => p.removeAttribute("aria-modal"));
  if (!open) return;
  open.querySelector(".pop").setAttribute("aria-modal", "true");
  for (let node = open.querySelector(".pop"); node.parentElement && node !== document.body; node = node.parentElement)
    for (const sib of node.parentElement.children)
      if (sib !== node && !sib.inert && !sib.matches(".pop-scrim, #toast, #conn, script")) { sib.inert = true; modalInert.push(sib); }
}

// Closes the open filter popover; `refocus` puts focus back on its button.
function closePops(refocus) {
  if (!S.pop) return;
  const summary = document.querySelector(`details[data-pop="${CSS.escape(S.pop)}"] summary`);
  S.pop = null;
  document.querySelectorAll("details[data-pop][open]").forEach((o) => o.removeAttribute("open"));
  syncPopModal();
  if (refocus) summary?.focus();
}

document.addEventListener("click", async (e) => {
  if (!e.target.closest(".fpop")) closePops();
  document.querySelectorAll("details.omenu[open]").forEach((m) => !m.contains(e.target) && m.removeAttribute("open"));
  if (e.target.closest(".omenu") && !e.target.closest("[data-action]")) return;
  const nav = e.target.closest("a[data-nav]");
  if (nav && !e.metaKey && !e.ctrlKey) { e.preventDefault(); return navigate(nav.getAttribute("href")); }
  const tab = e.target.closest("#status-tabs [data-status]");
  if (tab) { S.status = tab.dataset.status; storage("status", S.status); return renderSidebar(); }
  const spaceTab = e.target.closest("[data-space]");
  if (spaceTab) {
    S.space = spaceTab.dataset.space; storage("space", S.space); renderSidebar();
    if (location.pathname === "/feedback") renderFeedback();
    return location.pathname === "/map" && renderMap().catch(fail);
  }

  const a = e.target.closest("[data-action]");
  const d = S.d;
  if (!a) {
    // Clicking anywhere on an option (but not its links) toggles it.
    const opt = e.target.closest("[data-option]");
    if (opt && d?.status === "open" && !e.target.closest("a")) {
      if (e.target.matches(".pick")) S.focus = visibleIds().indexOf(opt.dataset.option);
      toggleSelect(opt.dataset.option);
    }
    return;
  }
  e.stopPropagation();
  const id = a.dataset.id;
  if (a.dataset.action.endsWith("-token")) a.closest("details.omenu")?.removeAttribute("open");
  switch (a.dataset.action) {
    case "drawer": return drawer();
    case "close-pop": return closePops(true);
    case "palette": return palette();
    case "edit-reason": return editReason();
    case "retry": return route();
    case "reload": return location.reload();
    case "view": ui().view = a.dataset.view; saveUi(); return renderDecision();
    case "exclude": a.closest("details")?.removeAttribute("open"); return e.altKey ? excludeWithReason(id) : exclude([id]);
    case "include": return act(() => api("POST", `/api/decisions/${d.id}/include`, { option_ids: [id] }), "Restored");
    case "exclude-filtered": {
      const { metas, filtered } = partition();
      const desc = describeFilters(metas);
      const reason = await ask({ title: `Rule out ${filtered.length} hidden option${filtered.length === 1 ? "" : "s"}?`,
        body: `<p>${filtered.map((o) => esc(o.label)).join(", ")} will be recorded as ruled out in the log. You can restore them later.</p>`,
        field: "Reason", value: `filtered out: ${desc}`, ok: "Rule out" });
      if (reason === null) return;
      return exclude(filtered.map((o) => o.id), reason || undefined, desc);
    }
    case "add-reason": a.closest("details")?.removeAttribute("open"); return excludeWithReason(id);
    case "deselect-hidden": {
      const vis = new Set(visibleIds());
      for (const s of [...S.selection]) if (!vis.has(s)) S.selection.delete(s);
      return renderDecision();
    }
    case "clear-filter": delete ui().filters[a.dataset.key]; saveUi(); return renderDecision();
    case "clear-text": ui().text = ""; saveUi(); return renderDecision();
    case "clear-all-filters": ui().filters = {}; ui().text = ""; S.pop = null; saveUi(); return renderDecision();
    case "resolve": return resolve();
    case "toggle-silence": {
      S.silenced.has(id) ? S.silenced.delete(id) : S.silenced.add(id);
      return setHtml($("#listeners-panel"), listenersHtml(d));
    }
    case "reopen": {
      // The server restarts a deadline that has already passed.
      const days = deadlineDays(d);
      const restarts = days && !isHigh(d) && (!d.due_at || new Date(d.due_at) <= Date.now());
      const note = await ask({ title: `Reopen ${d.id}?`, body: `<p>It goes back to open${restarts ? ` with a new ${days}-day deadline` : ""}, and its listeners hear <code>decision.reopened</code>.</p>`,
        field: "Note (optional)", ok: "Reopen" });
      if (note === null) return;
      return act(() => api("POST", `/api/decisions/${d.id}/reopen`, { note }), "Reopened");
    }
    case "cancel-decision": {
      const note = await ask({ title: `Cancel ${d.id}?`, body: `<p>${esc(d.source || "The requester")} is told it was withdrawn without a choice. You can reopen it later.</p>`,
        field: "Note (optional)", ok: "Cancel decision", cancel: "Keep open", danger: true });
      if (note === null) return;
      return act(() => api("POST", `/api/decisions/${d.id}/cancel`, { note }), "Cancelled");
    }
    case "extend": {
      const from = Math.max(Date.now(), new Date(d.due_at || 0).getTime());
      const due = new Date(from + Number(a.dataset.days) * 86400000).toISOString();
      return act(() => api("PATCH", `/api/decisions/${d.id}`, { due_at: due }), `Deadline moved to ${whenTime(due)}`);
    }
    case "priority": {
      const to = isHigh(d) ? "normal" : "high";
      return act(() => api("PATCH", `/api/decisions/${d.id}`, { priority: to }), to === "high" ? "High priority: it goes first" : "Normal priority");
    }
    case "suggest": return suggestOption();
    case "edit": S.editing = true; return renderDecision();
    case "cancel-edit": S.editing = false; return renderDecision();
    case "copy-install": copy(installCommand(S.config, S.config.auth && S.token), "install command"); return;
    case "roll-token": {
      const ok = await ask({ title: `Roll the token for ${a.dataset.name}?`, body: `<p>It gets a new secret and the old one stops working at once. Run the new install command (or <code>decide connect</code>) on that machine afterwards.</p>`, ok: "Roll token", danger: true });
      if (ok === null) return;
      try { showToken(await api("POST", `/api/tokens/${id}/roll`), "rolled"); renderSettings(); } catch (err) { fail(err); }
      return;
    }
    case "revoke-token": {
      const ok = await ask({ title: `Delete ${a.dataset.name}?`, body: `<p>Its token is revoked, so that machine's <code>decide</code>, agents and resumer lose access at once. Its decisions stay.</p>`, ok: "Delete machine", danger: true });
      if (ok === null) return;
      try { await api("DELETE", `/api/tokens/${id}`); toast(`Deleted ${a.dataset.name}`); await spacesChanged(); } catch (err) { fail(err); }
      return;
    }
    case "connect-token": {
      // Only a hash of the token is stored, so the full command can only be shown with a new secret.
      const ok = await ask({ title: `Connect ${a.dataset.name}`, body: `<p>This installs <code>decide</code>, the agent skill and the resumer, connected to the <strong>${esc(a.dataset.in)}</strong> space:</p>
        <pre class="install-cmd">${esc(installCommand(S.config, "<token>"))}</pre>
        <p class="hint">Already installed there? <code>decide connect ${esc(S.config.base_url)} --token &lt;token&gt;</code></p>
        <p>The token was shown only when it was created or last rolled; the server keeps just a hash of it. Roll it to get the command with a new token filled in. The old one stops working at once.</p>`, ok: "Roll and show command", cancel: "Close", danger: true });
      if (ok === null) return;
      try { showToken(await api("POST", `/api/tokens/${id}/roll`), "rolled"); renderSettings(); } catch (err) { fail(err); }
      return;
    }
    case "move-token": {
      const from = a.dataset.in;
      const to = await ask({ title: `Move ${a.dataset.name} to another space`, body: `<p>Its token stays the same, so nothing has to be reinstalled: <code>decide</code>, the agents and the resumer there see the new space from their next request, and no longer see <strong>${esc(from)}</strong>. What it created in ${esc(from)} stays there, and sessions on it waiting for those decisions aren't resumed.</p>`,
        field: "Space", value: from, choices: S.config.spaces.map((s) => ({ value: s.name, label: s.name })), ok: "Move" });
      if (to === null || to === from) return;
      try { await api("PATCH", `/api/tokens/${id}`, { space: to }); toast(`Moved ${a.dataset.name} to ${to}`); await spacesChanged(); } catch (err) { fail(err); }
      return;
    }
    case "token-feedback":
      try {
        await api("PATCH", `/api/tokens/${id}`, { feedback: a.checked });
        toast(a.checked ? `${a.dataset.name} asks its sessions for feedback once they're done` : `${a.dataset.name} no longer asks its sessions for feedback`);
      } catch (err) { fail(err); }
      return renderSettings();
    case "feedback-filter": S.feedbackStatus = a.dataset.status; return renderFeedback();
    case "feedback-report": {
      const f = S.feedback.find((x) => x.id === id);
      const issue = await ask({ title: `Report ${id} upstream`, ok: "Open the issue",
        body: `<p>This opens a new issue for the app's developers with the text below, for you to submit there. It leaves your server: take out anything about your own work that the point doesn't need.</p>`,
        fields: [{ name: "title", label: "Title", value: f.title, required: true }, { name: "body", label: "Description", value: f.body, multiline: true }] });
      if (issue === null) return;
      window.open(upstreamIssueUrl(f, issue), "_blank", "noopener");
      try { await api("PATCH", `/api/feedback/${id}`, { status: "reported", note: "" }); await loadList(); renderFeedback(); } catch (err) { fail(err); }
      return;
    }
    case "feedback-status": {
      const f = S.feedback.find((x) => x.id === id), to = a.dataset.status;
      let note = "";
      if (to !== "open") {
        note = await ask({ title: to === "done" ? `${id} is done` : `Dismiss ${id}`, body: `<p>${esc(f.title)}</p>`, field: to === "done" ? "What was done about it (optional)" : "Why not (optional)", multiline: true, ok: to === "done" ? "Mark done" : "Dismiss" });
        if (note === null) return;
      }
      try { await api("PATCH", `/api/feedback/${id}`, { status: to, note }); await loadList(); renderFeedback(); } catch (err) { fail(err); }
      return;
    }
    case "forget-resumer":
      try { await api("DELETE", `/api/resumer?machine=${encodeURIComponent(id)}`); renderSettings(); } catch (err) { fail(err); }
      return;
    case "space-deadline": {
      const v = await ask({ title: `Default deadline in ${id}`, body: `<p>New decisions in this space expire this many days after they're created unless they set their own. 0 means no default deadline. Leave it empty to use the server's ${esc(S.config.deadline_days)} days.</p>`,
        field: "Days", type: "number", value: a.dataset.days, ok: "Save" });
      if (v === null) return;
      try { await api("PATCH", `/api/spaces/${id}`, { deadline_days: v === "" ? null : Number(v) }); await spacesChanged(); } catch (err) { fail(err); }
      return;
    }
    case "space-color":
      try { await api("PATCH", `/api/spaces/${id}`, { color: a.dataset.color }); await spacesChanged(); } catch (err) { fail(err); }
      return;
    case "delete-space": {
      if (Number(a.dataset.decisions)) return toast(`${id} still has decisions, so it can't be deleted`, { error: true });
      const n = Number(a.dataset.tokens);
      const ok = await ask({ title: `Delete the ${id} space?`, body: `<p>${n ? `Its ${n} machine token${n === 1 ? " is" : "s are"} revoked. ` : ""}Its audit chain stays on record.</p>`, ok: "Delete space", danger: true });
      if (ok === null) return;
      try { await api("DELETE", `/api/spaces/${id}`); toast(`Deleted space ${id}`); await spacesChanged(); } catch (err) { fail(err); }
      return;
    }
    case "copy-gui-link": copy(`${location.origin}/#token=${encodeURIComponent(S.token)}`, "GUI link"); return;
    case "copy-resume": {
      await (d.resume_command ? copy(d.resume_command, "resume command") : copy(d.resume.session_id, "session ID"));
      if (d.resume_state && ["pending", "waiting", "failed"].includes(d.resume_state.status))
        toast("Copied. Paste it in a terminal to resume.", { undo: () => markResumed(), undoLabel: "Mark resumed" });
      return;
    }
    case "mark-resumed": return markResumed();
    case "resume-again": return resumeAgain(id, a.dataset.seq);
    case "copy-session-resume": {
      const r = S.session.session;
      return r.resume_command ? copy(r.resume_command, "resume command") : copy(r.session_id, "session ID");
    }
    case "wait-mark-resumed": {
      const goal = !d && S.goal;
      const run = () => api("POST", `/api/waits/${id}/resume-events`, { status: "manual", trigger_seq: Number(a.dataset.seq) || undefined });
      return goal ? goalAct(run, "Marked as resumed")
        : act(async () => { await run(); return api("GET", `/api/decisions/${d.id}`); }, "Marked as resumed");
    }
    case "wait-copy-resume": {
      const w = await api("GET", `/api/waits/${id}`);
      await copy(w.resume_command || w.resume.session_id, w.resume_command ? "resume command" : "session ID");
      toast("Copied. Paste it in a terminal to resume.");
      return;
    }
    case "wait-copy-prompt": {
      const w = await api("GET", `/api/waits/${id}`);
      await copy(w.resume_state.detail.prompt, "message");
      toast(`Copied. Paste it into the session in ${w.resume_state.detail.live.client}.`);
      return;
    }
    case "copy-resume-prompt": {
      await copy(d.resume_state.detail.prompt, "message");
      toast(`Copied. Paste it into the session in ${d.resume_state.detail.live.client}.`, { undo: () => markResumed(), undoLabel: "Mark resumed" });
      return;
    }
    case "add-dep": return addDependency();
    case "add-goal": {
      const v = await pickGoal({ title: `What is ${d.id} a step toward?`, body: `<p>Linking decisions to goals puts them on the map, next to why they were made.</p>`,
        space: d.space, exclude: new Set(d.goals.map((g) => g.goal)), ok: "Link" });
      return v && setGoals(d, [...d.goals.map((g) => g.goal), v], `Linked to ${v}`);
    }
    case "add-issue": {
      const { x, save } = issued(a.dataset.kind);
      const url = await ask({ title: `Where is ${x.id} being acted on?`, body: `<p>Paste the link to the issue in Linear, Jira, GitHub or any tracker. It's the record that the ${a.dataset.kind} is being carried out.</p>`,
        field: "Issue link", type: "url", placeholder: "https://linear.app/…/issue/LIN-42", ok: "Link" });
      return url && save([...x.issues, { url }], "Issue linked");
    }
    case "remove-issue": {
      const { x, save } = issued(a.dataset.kind);
      const gone = x.issues.find((i) => i.url === a.dataset.url);
      return save(x.issues.filter((i) => i !== gone), `Unlinked ${gone.key}`);
    }
    case "remove-goal": return setGoals(d, d.goals.map((g) => g.goal).filter((g) => g !== id), `Unlinked from ${id}`);
    case "new-goal": return newGoal(a.dataset.serves);
    case "map-tag": {
      const tags = mapTags(), t = a.dataset.tag;
      return setMapTags(tags.includes(t) ? tags.filter((x) => x !== t) : [...tags, t]);
    }
    case "map-tags-clear": return setMapTags([]);
    case "map-fold": return foldTray(a.dataset.key);
    case "list-tag": return setListTags(...cycleTag(a.dataset.tag, S.listTags, S.listNotTags));
    case "list-tags-clear": return setListTags([], []);
    case "list-inherit": S.listInherit = !S.listInherit; storage("listInherit", S.listInherit ? null : "0"); return renderSidebar();
    case "edit-goal": S.editingGoal = true; return renderGoal();
    case "cancel-goal-edit": S.editingGoal = false; return renderGoal();
    case "add-tag": S.addingTag = true; return tagged(a.dataset.kind).render();
    case "remove-tag": {
      const t = tagged(a.dataset.kind);
      return t.save(t.tags.filter((x) => x !== a.dataset.tag), `Removed #${a.dataset.tag}`);
    }
    case "copy-goal-ref": return copy(`[${S.goal.id}: ${S.goal.title}](${S.goal.url})`, "link");
    case "goal-status": {
      const g = S.goal, to = a.dataset.status;
      const note = await ask({ title: { achieved: `Mark ${g.id} achieved?`, abandoned: `Abandon ${g.id}?`, retired: `Retire ${g.id}?`, active: `Make ${g.id} active again?` }[to],
        body: to === "abandoned" ? `<p>Open decisions toward it are flagged, and the decisions made for it count as dead ends on the map. Say why, so the next person learns from it.</p>`
          : to === "retired" ? `<p>It isn't checked any more, and no sessions are started for it. Say why it no longer needs keeping.</p>`
          : g.status === "abandoned" && g.proof?.agreed && g.proof.ready && g.proof.command ? `<p>Its proof was agreed on and the work flagged done, so it runs at once.</p>` : "",
        field: to === "abandoned" || to === "retired" ? "Why? (recorded in the log)" : "Note (optional)", ok: { achieved: "Mark achieved", abandoned: "Abandon goal", retired: "Retire standard", active: "Reactivate" }[to], danger: to === "abandoned" || to === "retired" });
      if (note === null) return;
      return goalAct(() => api("PATCH", `/api/goals/${g.id}`, { status: to, note }), `${g.id} ${{ achieved: "achieved", abandoned: "abandoned", retired: "retired", active: "is active again" }[to]}`);
    }
    case "pause": {
      const g = S.goal, was = g.standard.paused;
      const v = await ask({ title: was ? `Pause ${g.id} until when?` : `Pause ${g.id}?`,
        body: `<p>For maintenance or a known cause. Until the pause ends, ${esc(g.id)} isn't checked, a missed check isn't a breach, and no session starts for it. It shows as paused, never as holding, and what you agreed on stays. The pause ends by itself, and then it's checked at once.</p>`,
        fields: [{ name: "for", label: "From now, for", value: "86400", choices: [["1 hour", 3600], ["6 hours", 21600], ["1 day", 86400], ["2 days", 172800], ["1 week", 604800], ["2 weeks", 1209600], ["30 days", 2592000]].map(([label, n]) => ({ label, value: String(n) })) },
          { name: "reason", label: "Why? (shown while it lasts, and recorded in the log)", value: was?.reason || "", required: true }], ok: was ? "Set" : "Pause" });
      if (!v) return;
      return goalAct(() => api("POST", `/api/goals/${g.id}/pause/agree`, { until: new Date(Date.now() + Number(v.for) * 1000).toISOString(), reason: v.reason }), `${g.id} is paused`);
    }
    case "ask-tick": return void (S.allowing.has(a.dataset.id) ? S.allowing.delete(a.dataset.id) : S.allowing.add(a.dataset.id));
    case "ask-allow": return answerAsk(a.dataset.id, "allow", "");
    case "ask-decline": {
      const note = await ask({ title: "Decline what it asks for?", body: "<p>It's told, and goes on with what it has.</p>", field: "Why? (optional: what to do instead helps it)", ok: "Decline" });
      return note === null ? undefined : answerAsk(a.dataset.id, "decline", note);
    }
    case "pause-agree": {
      const g = S.goal, asked = g.standard.pause_asked;
      return goalAct(() => api("POST", `/api/goals/${g.id}/pause/agree`, { until: asked.until, reason: asked.reason }), `${g.id} is paused`);
    }
    case "pause-decline": return goalAct(() => api("DELETE", `/api/goals/${S.goal.id}/pause/asked`), "Declined");
    case "unpause": return goalAct(() => api("DELETE", `/api/goals/${S.goal.id}/pause`), `${S.goal.id} is checked again`);
    case "proof-agree": {
      const g = S.goal, p = g.proof;
      const shown = p.visuals.length ? ` and ${p.visuals.length === 1 ? "its visual" : `its ${p.visuals.length} visuals`}` : "";
      const how = p.judged ? `once ${p.command ? `<code>${esc(p.command)}</code> exits 0 on ${esc(p.machine)} and ` : ""}you've looked at the result and passed it`
        : `if <code>${esc(p.command)}</code> exits 0 on ${esc(p.machine)}`;
      const ok = await ask(g.kind === "standard"
        ? { title: `Agree on how ${g.id} is checked?`, body: `<p>You're committing to this, its words${shown}, as what holding means: <code>${esc(p.command)}</code> runs on ${esc(p.machine)} ${everyWords(p.every)}, and exit 0 means it holds, 3 a notice, anything else a breach${p.start ? `. When it's ${esc(p.start.on.join(" or "))}, a fresh ${esc(p.start.agent)} session starts on ${esc(p.start.machine)}` : ""}. Any change to the check is logged and has to be agreed on again.</p>${p.start ? `<p>That session's permissions: ${leashHtml(p.start)}. You're agreeing to that too: nobody watches it. Giving it more (wider permissions, more allowed tools, another agent, directory or machine) has to be agreed on again; giving it less, or changing when it starts, is only logged.</p>${p.start.instructions ? `<p>It isn't told to create an outcome for the incident and propose its proof, as a standard's sessions usually are, but to follow the standard's own instructions. You're agreeing to them as well, and other ones have to be agreed on again:</p><div class="proof-script"><pre>${esc(p.start.instructions)}</pre></div>` : ""}` : ""}`, ok: "Agree" }
        : { title: `Agree on how ${g.id} is proved?`, body: `<p>You're committing to this, its words${shown}, as what success looks like: ${how}, ${esc(g.id)} is achieved.${p.command ? ` It runs by itself ${p.ready ? "now, since the goal is already flagged as achieved" : "whenever the agent flags the goal as achieved"}: nobody asks you first${p.judged ? "" : ", and passing closes the goal"}.` : ""} Any change to it is logged and has to be agreed on again.</p>`, ok: "Agree" });
      if (ok === null) return;
      return goalAct(() => api("POST", `/api/goals/${g.id}/proof/agree`, { hash: p.hash, ...(g.kind === "standard" ? { start: p.start } : {}) }), "Agreed");
    }
    case "proof-run": return goalAct(() => api("POST", `/api/goals/${S.goal.id}/proof/run`), "Asked for the proof");
    case "visual-open": return openVisual(a);
    case "proof-pass": {
      const g = S.goal;
      const reason = await ask({ title: `Pass ${g.id}?`, body: `<p>You've looked at the result and it's what you agreed on: ${esc(g.id)} is marked achieved.</p>`, field: "Note for the agent (optional)", ok: "Pass" });
      if (reason === null) return;
      return goalAct(() => api("POST", `/api/goals/${g.id}/proof/verdict`, { hash: g.proof.hash, passed: true, reason }), "Passed");
    }
    case "proof-fail": {
      const g = S.goal;
      const v = await ask({ title: `Fail ${g.id}'s result?`, ok: "Fail it", danger: true, fields: [
        { name: "why", label: "What's wrong", choices: [{ value: "work", label: "It doesn't match what we agreed on" }, { value: "proof", label: "We agreed on the wrong thing: the proof has to change" }] },
        { name: "reason", label: "Why? The agent works from this", multiline: true, required: true }] });
      if (!v) return;
      return goalAct(() => api("POST", `/api/goals/${g.id}/proof/verdict`, { hash: g.proof.hash, passed: false, reason: v.reason, wrong_proof: v.why === "proof" }),
        v.why === "proof" ? "Failed: the agent proposes the proof anew" : "Failed: the agent fixes it");
    }
    case "goal-copy-prompt": {
      const st = S.goal.steward_state;
      await copy(st.detail.prompt, "message");
      toast(`Copied. Paste it into the session in ${st.detail.live.client}.`, { undo: () => markGoalResumed(), undoLabel: "Mark resumed" });
      return;
    }
    case "goal-mark-resumed": return markGoalResumed();
    case "goal-copy-resume": {
      const g = S.goal;
      return g.steward_command ? copy(g.steward_command, "resume command") : copy(g.steward.session_id, "session ID");
    }
    case "steward-appoint": return appointSteward(S.goal);
    case "steward-remove": {
      const g = S.goal;
      const ok = await ask({ title: `Remove ${g.id}'s steward?`, ok: "Remove", danger: true,
        body: `<p>The ${esc(g.steward.agent)} session isn't told about this goal any more: nobody hears that you agree to its proof, or answers your comments. If it's working now, it isn't stopped.</p>` });
      return ok === null ? undefined : goalAct(() => api("DELETE", `/api/goals/${g.id}/steward`), "Removed");
    }
    case "proof-remove": {
      const ok = await ask({ title: `Remove ${S.goal.id}'s proof?`, body: `<p>The log keeps what was agreed on and every run.</p>`, ok: "Remove proof", danger: true });
      if (ok === null) return;
      return goalAct(() => api("DELETE", `/api/goals/${S.goal.id}/proof`), "Proof removed");
    }
    case "add-serves": {
      const g = S.goal;
      const v = await pickGoal({ title: `What does ${g.id} serve?`, body: `<p>The larger goal this one is a step toward.</p>`, space: g.space,
        exclude: new Set([g.id, ...g.serves.map((s) => s.goal), ...goalDescendants(g.id)]), ok: "Link" });
      return v && goalAct(() => api("PATCH", `/api/goals/${g.id}`, { serves: [...g.serves.map((s) => s.goal), v] }), `Serves ${v}`);
    }
    case "remove-serves": return goalAct(() => api("PATCH", `/api/goals/${S.goal.id}`, { serves: S.goal.serves.map((s) => s.goal).filter((x) => x !== id) }), "Unlinked");
    case "link-decision": {
      const g = S.goal;
      const linked = new Set(g.decisions.map((x) => x.decision));
      const choices = S.list.filter((x) => x.space === g.space && !linked.has(x.id))
        .map((x) => ({ value: x.id, label: `${x.id} · ${x.title}${x.status === "open" ? "" : ` (${x.status})`}` }));
      if (!choices.length) return toast("Every decision in this space is already linked to it", { info: true });
      const v = await ask({ title: `Link a decision to ${g.id}`, body: `<p>Which decision is a step toward “${esc(g.title)}”? Past decisions count too: that's how the map shows what led where.</p>`, field: "Decision", choices, ok: "Link" });
      if (!v) return;
      return goalAct(() => relinkGoals(v, (goals) => [...goals, g.id]), `Linked ${v}`);
    }
    case "unlink-decision": {
      const gid = S.goal.id;
      return goalAct(() => relinkGoals(id, (goals) => goals.filter((x) => x !== gid)), `Unlinked ${id}`);
    }
    case "remove-dep": return setDependencies(d.depends_on.filter((x) => x.decision !== id), "Dependency removed");
    case "decide-anyway": {
      const ok = await ask({ title: `Decide ${d.id} now?`, body: `<p>This removes its dependency on ${esc(d.waiting_on.join(" and "))}, so ${esc(d.source || "the requester")} can't count on that being settled first. Its deadline starts now.</p>`, ok: "Remove dependency" });
      if (ok === null) return;
      return setDependencies(d.depends_on.filter((x) => x.state !== "waiting"), "Unlocked");
    }
    case "still-holds": {
      // Same choice and reason, confirmed against what changed. Nobody needs to act on it again.
      const silence = (S.listeners || []).filter((l) => l.silenceable).map((l) => l.id);
      return act(() => api("POST", `/api/decisions/${d.id}/resolve`, { selected: d.resolution.selected, note: d.resolution.note, silence }), "Confirmed");
    }
    case "copy-ref": return copy(`[${d.id}: ${d.title}](${d.url})`, "link");
    case "export-md": return exportDecision(d);
    case "copy-provenance": {
      const r = d.resolution;
      const picked = d.selected_options.map((o) => o.label).join(", ") || "nothing";
      return copy([`Decision: ${d.title}`, `Choice: ${picked}`, ...(r.note ? [`Reason: ${r.note.trim()}`] : []), `Link: ${d.url}`].join("\n"), "decision record");
    }
    case "cancel-attr": return act(() => api("DELETE", `/api/decisions/${d.id}/attribute-requests/${encodeURIComponent(a.dataset.key)}`), "Request withdrawn");
    case "redeliver": return act(async () => { await api("POST", `/api/deliveries/${id}/redeliver`); return null; }, "Re-firing").then(() => d && loadDecision(d.id, { keepSelection: true }));
    case "toggle-hook": try { await api("PATCH", `/api/webhooks/${id}`, { active: a.dataset.active !== "true" }); renderSettings(); } catch (err) { fail(err); } return;
    case "delete-hook": if (await ask({ title: "Delete this webhook?", body: `<p>It stops receiving events and its pending retries are cancelled. Past deliveries stay on record.</p>`, ok: "Delete", danger: true }) !== null) { try { await api("DELETE", `/api/webhooks/${id}`); renderSettings(); } catch (err) { fail(err); } } return;
  }
});

const setDependencies = (deps, okMsg) =>
  act(() => api("PATCH", `/api/decisions/${S.d.id}`, { depends_on: deps.map(({ decision, when, note }) => ({ decision, when, note })) }), okMsg);

async function addDependency() {
  const d = S.d;
  const v = await ask({ title: `What does ${d.id} depend on?`, body: `<p>Until that decision is made, this one is locked and out of your way, and it won't expire. Its deadline starts once it unlocks.</p>`,
    field: "Decision", placeholder: "D-12", ok: "Add dependency" });
  if (!v) return;
  return setDependencies([...d.depends_on, { decision: v }], "Dependency added");
}

function markGoalResumed() {
  const g = S.goal;
  return goalAct(() => api("POST", `/api/goals/${g.id}/resume-events`, { status: "manual", trigger_seq: g.steward_state?.trigger_seq }), "Marked as resumed");
}
// Has the resumer on the session's machine wake it again with the latest news (`decide resume`).
async function resumeAgain(id, seq) {
  const kind = { G: "goals", W: "waits" }[id[0]] || "decisions";
  try {
    await api("POST", `/api/${kind}/${id}/resume-events`, { status: "requested", trigger_seq: Number(seq) || undefined });
    toast(`Asked the resumer to resume ${id}'s session again`);
    if (location.pathname.startsWith("/s/") && S.session) await loadSession(S.session.session_id);
    else if (S.goal && location.pathname.startsWith("/g/")) await loadGoal(S.goal.id);
    else if (S.d) await loadDecision(S.d.id, { keepSelection: true });
    loadList();
  } catch (e) { fail(e); }
}

function markResumed() {
  const d = S.d;
  return act(() => api("POST", `/api/decisions/${d.id}/resume-events`, { status: "manual", trigger_seq: d.resume_state?.trigger_seq }), "Marked as resumed");
}

// The note and listener choices survive a failed attempt; the button is disabled while it's in flight.
// The reason is written in a dialog, so it has room for more than a line.
async function editReason() {
  const d = S.d;
  const note = await ask({ title: "Why this choice?", body: `<p>Optional. Shown to ${esc(d.source || "the requester")} and kept in the decision record. Markdown works.</p>`,
    field: "Reason", value: S.notes[d.id] || "", multiline: true, ok: "Done" });
  if (note === null || S.d?.id !== d.id) return;
  if (note) S.notes[d.id] = note; else delete S.notes[d.id];
  renderDecision();
  // On the Decide button when it's ready, so ⌘↵ or Enter decides from here.
  const btn = $('[data-action="resolve"]');
  (btn && !btn.disabled ? btn : [...document.querySelectorAll('[data-action="edit-reason"]')].find((el) => el.offsetParent))?.focus();
}

async function resolve() {
  const d = S.d;
  if (S.resolving) return;
  const note = S.notes[d.id] || "";
  const { metas } = partition();
  const filters = describeFilters(metas) || undefined;
  const silence = [...S.silenced];
  // A wait that still waits for something else isn't told yet.
  const told = (S.listeners || []).filter((l) => !S.silenced.has(l.id) && !(l.left || []).some((x) => x !== d.id)
    && l.events.some((e) => ["*", "decision.*", "decision.resolved"].includes(e))).length;
  S.resolving = true;
  renderDecision();
  S.resolveError = null;
  let ok = false;
  try {
    // What you ticked it may do goes first, so the session has it when your choice wakes it.
    for (const x of (d.permission_asks || []).filter((x) => S.allowing.has(x.id))) {
      await api("POST", `/api/permissions/${encodeURIComponent(x.id)}/allow`, {});
      S.allowing.delete(x.id);
    }
    await api("POST", `/api/decisions/${d.id}/resolve`, { selected: [...S.selection], note, filters, silence });
    ok = true;
    S.resolving = false;
    await loadDecision(d.id, { keepSelection: true });
    toast(`${d.id} decided${told > 0 ? ` · notifying ${told}` : ""}${silence.length ? ` · ${silence.length} not notified` : ""}`);
    loadList();
  } catch (e) { S.resolveError = { id: d.id, message: e.message || String(e) }; fail(e); }
  S.resolving = false;
  if (ok) { delete S.notes[d.id]; S.silenced = new Set(); }
  if (S.d?.id !== d.id) return;
  renderDecision();
  // On a phone the outcome, and the way to the next decision, are screens above where you decided.
  if (ok && narrow.matches) scroller().scrollTop = 0;
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && document.body.classList.contains("drawer-open")) return drawer(false);
  if (e.key === "Escape" && S.pop) return closePops(true);
  const menu = document.querySelector("details.omenu[open]");
  if (e.key === "Escape" && menu) { menu.removeAttribute("open"); return menu.querySelector("summary").focus(); }
  if (S.pop || menu) return;
  if (!S.d || S.editing || S.d.status !== "open" || dialogOpen()) return;
  const el = document.activeElement;
  // Enter and space belong to a focused button, link or disclosure.
  if (["BUTTON", "A", "SUMMARY"].includes(el?.tagName) && (e.key === "Enter" || e.key === " ")) return;
  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
    const btn = $('[data-action="resolve"]');
    if (btn && !btn.disabled) { e.preventDefault(); resolve(); }
    return;
  }
  if (isTyping()) { if (e.key === "Escape") el.blur(); return; }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  // Option shortcuts apply when nothing in particular has focus, or an option does; other controls keep their keys.
  const inOptions = !el || el === document.body || el.id === "main" || !!el.closest?.("[data-option]");
  if (!inOptions && e.key !== "/") return;
  const ids = visibleIds();
  // A focused option control is the cursor.
  const at = el?.dataset?.pick ? ids.indexOf(el.dataset.pick) : S.focus;
  const moveTo = (i) => { S.focus = i; renderDecision(); const p = $(`[data-pick="${CSS.escape(ids[i])}"]`); p?.focus(); p?.closest("[data-option]")?.scrollIntoView({ block: "nearest" }); };
  if (e.key === "/") { e.preventDefault(); $("#opt-text")?.focus(); }
  else if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); if (ids.length) moveTo(Math.min(ids.length - 1, at + 1)); }
  else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); if (ids.length) moveTo(Math.max(0, at - 1)); }
  else if (e.key === " " && el?.dataset?.pick) return; // the checkbox toggles itself
  else if ((e.key === " " || e.key === "Enter") && ids[at]) { e.preventDefault(); S.focus = at; toggleSelect(ids[at]); $(`[data-pick="${CSS.escape(ids[at])}"]`)?.focus(); }
  else if (e.key === "x" && ids[at]) { e.preventDefault(); S.focus = Math.min(at, ids.length - 2); exclude([ids[at]]); }
});

setInterval(async () => {
  if (document.hidden) return;
  try {
    // Who waits live changes without an event.
    if (S.goal) {
      const id = S.goal.id, { listeners } = await api("GET", `/api/goals/${id}/listeners`);
      if (S.goal?.id === id) { S.goalListeners = listeners; setHtml($("#goal-listeners"), goalListenersHtml(S.goal)); }
    }
    if (!S.d) return;
    [S.listeners, S.resumer] = await Promise.all([
      api("GET", `/api/decisions/${S.d.id}/listeners`).then((r) => r.listeners),
      api("GET", resumerPath(S.d)),
    ]);
    setHtml($("#listeners-panel"), listenersHtml(S.d));
    setHtml($("#resume-card"), resumeHtml(S.d));
  } catch {}
}, 5000);

// A run that's going on reports what it's doing with the resumer's heartbeats, which no event announces: look
// again now and then while the page shows one.
const running = (st) => (st?.status === "held" ? st.wait.resume_state : st)?.status === "started";
setInterval(async () => {
  if (document.hidden || dialogOpen() || isTyping()) return;
  try {
    if (S.d && running(S.d.resume_state)) {
      const d = await api("GET", `/api/decisions/${S.d.id}`);
      if (S.d?.id === d.id) { S.d.resume_state = d.resume_state; setHtml($("#resume-card"), resumeHtml(S.d)); }
    } else if (S.goal && running(S.goal.steward_state)) await loadGoal(S.goal.id);
    else if (S.session && location.pathname.startsWith("/s/") && S.session.state === "working") await loadSession(S.session.session_id);
  } catch {}
}, 20000);

// Countdowns tick without waiting for an event.
setInterval(() => {
  if (document.hidden) return;
  renderSidebar();
  if (S.d) setHtml($("#deadline-card"), deadlineHtml(S.d));
}, 30000);

$("#search").addEventListener("input", (e) => { S.q = e.target.value; renderSidebar(); });
window.addEventListener("popstate", (e) => showAt(e.state?.scroll ?? (location.hash ? null : 0)));

// ------------------------------------------------------------------ command palette (⌘K)

function palette() {
  if (dialogOpen()) return;
  const dlg = document.createElement("dialog");
  dlg.className = "dialog palette";
  dlg.setAttribute("aria-label", "Jump to");
  dlg.innerHTML = `<div class="pal-search">${icon("search", 16)}<input type="text" placeholder="Jump to a decision or command…" aria-label="Search decisions and commands" role="combobox" aria-expanded="true" aria-controls="pal-list" autocomplete="off"><span class="kbd">esc</span></div>
    <ul class="pal-list" id="pal-list" role="listbox"></ul>
    <div class="pal-foot"><span><span class="kbd">↑</span><span class="kbd">↓</span> move</span><span><span class="kbd">↵</span> open</span><span><span class="kbd">esc</span> close</span><span class="pal-more"></span></div>`;
  document.body.append(dlg);
  const input = dlg.querySelector("input"), list = dlg.querySelector("ul");
  const back = document.activeElement;
  let navigated = false;
  const commands = [
    ...Object.entries(STATUS_NAMES).map(([k, v]) => ({ kind: "cmd", icon: "filter", label: `Show ${v.toLowerCase()} decisions`, run: () => { S.status = k; storage("status", k); renderSidebar(); drawer(true); } })),
    { kind: "cmd", icon: "map", label: "Map of goals and decisions", run: () => navigate("/map") },
    { kind: "cmd", icon: "target", label: "New goal…", run: () => newGoal() },
    { kind: "cmd", icon: "terminal", label: "Agent sessions", run: () => navigate("/sessions") },
    { kind: "cmd", icon: "message", label: "Feedback from agents", run: () => navigate("/feedback") },
    { kind: "cmd", icon: "settings", label: "Settings", run: () => navigate("/settings") },
    ...(S.d ? [{ kind: "cmd", icon: "copy", label: `Copy link to ${S.d.id}`, run: () => copy(`[${S.d.id}: ${S.d.title}](${S.d.url})`, "link") }] : []),
    ...(S.goal ? [{ kind: "cmd", icon: "copy", label: `Copy link to ${S.goal.id}`, run: () => copy(`[${S.goal.id}: ${S.goal.title}](${S.goal.url})`, "link") }] : []),
    ...(S.d?.status === "open" ? [{ kind: "cmd", icon: "link", label: `Make ${S.d.id} depend on another decision…`, run: addDependency }] : []),
  ];
  const decisions = [...S.list.filter((d) => d.status === "open").sort(byImportance), ...S.list.filter((d) => d.status !== "open")]
    .map((d) => ({ kind: "decision", d, label: d.title, run: () => navigate(`/d/${d.id}`) }));
  const goals = [...S.goals.filter((g) => g.status === "active"), ...S.goals.filter((g) => g.status !== "active")]
    .map((g) => ({ kind: "goal", g, label: g.title, run: () => navigate(`/g/${g.id}`) }));
  const GROUPS = { decision: "Decisions", goal: "Goals", cmd: "Commands" };
  let items = [], at = 0;
  const draw = () => {
    const q = input.value.trim().toLowerCase();
    const hit = (t) => q.split(/\s+/).every((w) => t.toLowerCase().includes(w));
    const ds = decisions.filter((x) => !q || hit(`${x.d.id} ${x.d.title} ${x.d.source || ""} ${x.d.status}`));
    const gs = goals.filter((x) => !q || hit(`${x.g.id} ${x.g.title} ${x.g.status}`));
    const cs = commands.filter((c) => !q || hit(c.label));
    items = [...ds.slice(0, 12), ...gs.slice(0, 6), ...cs];
    at = Math.min(at, Math.max(0, items.length - 1));
    dlg.querySelector(".pal-more").textContent = ds.length > 12 ? `Showing 12 of ${ds.length} decisions` : "";
    const group = (i) => i === 0 || items[i - 1].kind !== items[i].kind ? `<li class="pal-group" role="presentation">${GROUPS[items[i].kind]}</li>` : "";
    list.innerHTML = items.length ? items.map((x, i) => `${group(i)}<li role="option" id="pal-${i}" aria-selected="${i === at}" class="${i === at ? "on" : ""}" data-i="${i}">
      ${x.kind === "decision" ? `${statusIcon(x.d)}<span class="pal-label">${esc(x.d.title)}</span><span class="pal-meta">${esc(x.d.id)}${isWaiting(x.d) ? ` · after ${esc(x.d.waiting_on[0])}` : x.d.status === "open" && x.d.due_at ? ` · ${until(x.d.due_at)}` : ` · ${esc(x.d.status)}`}</span>`
        : x.kind === "goal" ? `${goalIcon(x.g, 15)}<span class="pal-label">${esc(x.g.title)}</span><span class="pal-meta">${esc(x.g.id)}${x.g.status === "active" ? "" : ` · ${esc(x.g.status)}`}</span>`
        : `${icon(x.icon, 15)}<span class="pal-label">${esc(x.label)}</span>`}</li>`).join("")
      : `<li class="pal-empty">No matches</li>`;
    input.setAttribute("aria-activedescendant", items.length ? `pal-${at}` : "");
    list.querySelector(".on")?.scrollIntoView({ block: "nearest" });
  };
  const go = (i) => { const x = items[i]; if (!x) return; navigated = true; dlg.close(); x.run(); };
  input.addEventListener("input", () => { at = 0; draw(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); at = Math.min(items.length - 1, at + 1); draw(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); at = Math.max(0, at - 1); draw(); }
    else if (e.key === "Enter") { e.preventDefault(); go(at); }
  });
  list.addEventListener("click", (e) => { const li = e.target.closest("[data-i]"); if (li) go(+li.dataset.i); });
  list.addEventListener("mousemove", (e) => { const li = e.target.closest("[data-i]"); if (li && +li.dataset.i !== at) { at = +li.dataset.i; draw(); } });
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
  dlg.addEventListener("close", () => { dlg.remove(); if (!navigated) back?.focus?.(); });
  draw();
  dlg.showModal();
  input.focus();
}
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); palette(); }
}, true);

// ------------------------------------------------------------------ boot

(async function boot() {
  $("#drawer-btn").innerHTML = icon("menu", 20);
  $("#conn").innerHTML = `${icon("wifi", 15)}Reconnecting… live updates paused<button class="btn small ghost" data-action="reload">Reload</button>`;
  $("#decision-list").innerHTML = Array.from({ length: 5 }, () => `<div class="skel skel-item"></div>`).join("");
  renderSkeleton();
  $("#mb-settings").innerHTML = icon("settings", 18);
  $("#settings-btn").innerHTML = icon("settings", 16);
  $("#map-btn").innerHTML = icon("map", 16);
  $("#feedback-btn").innerHTML = icon("message", 16);
  $("#sessions-btn").innerHTML = icon("terminal", 16);
  $("#mb-sessions").innerHTML = icon("terminal", 18);
  $("#mb-feedback").innerHTML = icon("message", 18);
  $("#mb-map").innerHTML = icon("map", 18);
  $("#logo-mark").innerHTML = icon("check", 14);
  $("#search-wrap").insertAdjacentHTML("afterbegin", icon("search", 15));
  $("#search-wrap").insertAdjacentHTML("beforeend", `<button class="kbd pal-hint" data-action="palette" title="Jump to anything (⌘K)" aria-label="Open command palette">⌘K</button>`);
  syncInert();
  // Live updates that arrived while typing are applied once you leave the field.
  document.addEventListener("focusout", () => setTimeout(() => {
    if (S.stale && S.d && !isTyping()) { S.stale = false; loadDecision(S.d.id, { keepSelection: true }); }
  }, 0));
  try {
    S.config = await api("GET", "/api/config");
    await loadList();
    await showAt(history.state?.scroll ?? null);  // a phone reloads pages it dropped: stay where you were
    poll();
  } catch (e) {
    renderError(e, "reload");
  }
})();
