import { render } from "/assets/lit-html/3.3.3/lit-html.js";
import { view } from "./sections.mjs";
import { ROUNDS } from "./names.mjs";

export const EFFORTS = ["low", "medium", "high", "xhigh", "max"];
export const INHERIT = "inherit";  // the option that clears the layer's own value
export const SOURCES = { default: "built-in default", global: "global", machine: "this machine",
  project: "this project", builder: "the builder's value" };
export const LAYERS = { project: "This project", machine: "This machine", global: "All projects" };
export const NUMBERS = [...ROUNDS.map(([f]) => f), "challenge_wait", "minutes", "sessions", "curator_threshold",
  "steer_share", "intervention_cap", "sample_rate", "update_check_hours_owlbear", "update_check_hours_pds",
  "update_check_hours_impeccable", "stale_factor", "purge_days", "preflight_cap", "preflight_budget", "recall_limit",
  "explore_slots", "challenge_slots"];  // whole numbers
// Credit limits (D-01M5XCD49YHHR1NQKKY8TQD0C3): credit amounts, a fraction allowed.
export const CREDITS = ["look_credit_limit", "retro_run_credit_limit", "replay_run_credit_limit"];
// What a memory rating is worth: a fraction allowed.
export const POINTS = ["outstanding_boost", "unremarkable_penalty"];
// A typed number as sent: a whole number for NUMBERS, a decimal one for CREDITS and POINTS; other text as typed, which
// the server refuses with its reason.
export function typedNumber(field, value) {
  if (CREDITS.includes(field) || POINTS.includes(field)) return /^\d+(\.\d+)?$/.test(value) ? Number(value) : value;
  return /^\d+$/.test(value) ? Number(value) : value;
}
export const WRITE = 60000;  // a save commits and pushes the shared settings repository (TD-64): a network round trip
// Answers of one kind that overlap and settle in any order, as the bar's reads do. *take*: an older one's data never
// replaces a newer one's, and a newer one that failed never discards what an older one brought. *says*: whether this
// answer, failed or not, is the newest to settle, so an older one never clears or replaces a newer one's failure.
// *shown* marks a write's answer as shown.
export function turns() {
  let begun = 0, last = 0, said = 0;
  return {
    ask: () => ++begun,
    take(n) {
      if (n <= last) return false;
      last = n;
      return true;
    },
    says(n) {
      if (n <= said) return false;
      said = n;
      return true;
    },
    shown() { last = said = ++begun; },
  };
}

// Everything shown comes from here (TD-264): drafts per layer ("role.field" -> as typed), the folder being typed and
// the offered models once read.
const asked = new URLSearchParams(location.search);
export const state = {
  loaded: null, saving: false, offered: null, modelsNote: "", error: "", layerNotice: "", status: "",
  layer: ["machine", "global"].includes(asked.get("layer")) ? asked.get("layer") : "project",  // as a link names it
  group: "overview",  // the group shown; drafts of every group stay meanwhile
  folder: null,
  machine: null, others: [], unread: [],  // the machine's values and the other projects' settings (TD-243)
  everything: false,  // the overview shows every setting, not only those a project sets apart (TD-295)
  filter: "all",  // the layered groups' rows shown: all, unset, set (on the edited layer) or unsaved
  kept: new Set(),  // the Unsaved filter's rows once edited ("layer:id"), kept while the edit is undone
  machineDraft: null, machineSaving: false,  // the machine's settings as edited, before they are saved
  machineText: null,  // a list setting's text as typed, until a save
  machineUnread: "",  // why this machine's settings could not be read, until a read succeeds
  // Owner edited or cleared a project Merge and cleanup preference; kept until a save publishes.
  prefsReview: false,
  reads: null, readsSeen: "", reading: false, readsError: "",  // the outside reads as last shown (#810)
  layered: false,  // whether a read of the layers has ended; until then the page shows only the loading indicator
};
export const drafts = { project: {}, machine: {}, global: {} };
// The way back a Metrics compaction row's link gave: kept only when it is this host's own Metrics page
// (D-01M69M8E5TF2H6W6P78Y9VPJJB), so a crafted address never sends the owner elsewhere.
export const back = (() => {
  try {
    const to = new URL(asked.get("back") ?? "", location.origin);
    return to.origin === location.origin && to.pathname === "/metrics" ? `${to.pathname}${to.search}${to.hash}` : "";
  } catch {
    return "";
  }
})();
// arrived: models read while a setting held the focus, applied once it leaves; target: a selector of the element an
// address named (a row, a heading), focused once it shows; an object since a module cannot reassign another's binding
export const page = { arrived: null, target: null };

export function show() {
  const focused = document.activeElement, label = focused?.getAttribute?.("label");
  render(view(), document.getElementById("page"));
  if (label && !focused.isConnected) keepFocus(label);
  const target = page.target && document.querySelector(page.target);
  if (target) {
    page.target = null;
    reveal(target);
  }
}

// A control a render replaced while it held the focus (a select whose words changed with a read or an edit) hands
// the focus to the control now under its *label*, unless the owner moved it meanwhile.
function keepFocus(label) {
  const next = document.querySelector(`[label="${CSS.escape(label)}"]`);
  Promise.resolve(next?.componentOnReady?.()).then(() => {
    if (next?.isConnected && document.activeElement === document.body) next.focus({ preventScroll: true });
  });
}

// A setting the shown layer cannot hold is read-only: its row takes the focus.
function destination(target) {
  return (target.matches("p-table-row, p-table-cell, div")
    ? target.querySelector(":is([data-key], [id^='machine-'], [id^='global-machine-'], p-select, p-input-text, "
      + "p-segmented-control):not([disabled])")
    : null) ?? target;
}

// Model choices can replace the first control before its readiness promise settles.
async function readyTarget(target, signal) {
  while (target.isConnected && !signal.aborted) {
    const into = destination(target);
    let wake;
    const replaced = new Promise((resolve) => { wake = resolve; });
    const changed = new MutationObserver(() => { if (!into.isConnected) wake(); });
    changed.observe(document.getElementById("page"), { childList: true, subtree: true });
    signal.addEventListener("abort", wake, { once: true });
    try {
      await Promise.race([into.componentOnReady?.(), replaced]);
    } finally {
      changed.disconnect();
      signal.removeEventListener("abort", wake);
    }
    if (into.isConnected) return into;
  }
  return null;
}

// Focus the row's current control once ready; owner input ends the focus and scroll recovery.
async function reveal(target) {
  const owner = new AbortController();
  for (const type of ["keydown", "pointerdown", "wheel"]) {
    addEventListener(type, () => owner.abort(), { capture: true, signal: owner.signal });
  }
  let into = await readyTarget(target, owner.signal);
  if (!into || owner.signal.aborted) {
    owner.abort();
    return;
  }
  const block = into === target ? "start" : "center";
  into.scrollIntoView({ block });
  let top = into.getBoundingClientRect().top;
  for (let frame = 0, kept = 0; frame < 60 && kept < 10 && !owner.signal.aborted; frame++) {
    if (!into.isConnected) {
      into = await readyTarget(target, owner.signal);
      if (!into || owner.signal.aborted) break;
      kept = 0;
    }
    if (into.getBoundingClientRect().top !== top) {
      into.scrollIntoView({ block });
      top = into.getBoundingClientRect().top;
      kept = 0;
    }
    if (into.matches(":focus")) kept++;
    else into.focus({ preventScroll: true });
    await new Promise(requestAnimationFrame);
  }
  owner.abort();
}

// Render, applying arrived models only once no setting holds the focus, so they never replace the control in use.
export function showIdle() {
  const using = document.activeElement?.closest?.("main [data-key]");
  if (!using && page.arrived) {
    [state.offered, state.modelsNote, page.arrived] = [page.arrived.offered, page.arrived.note, null];
  }
  show();
  if (using && page.arrived) {
    document.querySelector("main").addEventListener("focusout", () => setTimeout(showIdle), { once: true });
  }
}

export function notify(message) {
  state.error = message ? message.charAt(0).toUpperCase() + message.slice(1) : "";
  show();
}

export function shown(value) {
  if (Array.isArray(value)) return value.length ? value.join(", ") : "none";
  if (typeof value === "boolean") return value ? "yes" : "no";
  return String(value);
}
