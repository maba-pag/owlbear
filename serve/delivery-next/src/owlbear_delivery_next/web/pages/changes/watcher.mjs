import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";
import { toggle, info, text } from "./widgets.mjs";
import { entries } from "./reports.mjs";

// W1a: the watcher only reports. A report says a command was observed writing somewhere, never that it wrote.
const WRITER = "writer"; // the source of a run's summary row: what its writer did not record

function plural(n, one) {
  return `${n} ${one}${n === 1 ? "" : "s"}`;
}

// The Change's "Watcher" list: outside writes first, calls not classified yet apart and counted on their own.
export function watcherSection(w) {
  return w ? info("Watcher", watcherParts(w)) : nothing;
}

// What the watcher list holds, also as a stop's evidence fold.
export function watcherParts(w) {
  const calls = w.reports.filter((r) => r.source !== WRITER), lost = w.reports.filter((r) => r.source === WRITER);
  const outside = calls.filter((r) => r.targets.length), open = calls.filter((r) => !r.targets.length);
  const state = w.on === false ? "The watcher is off for this project: nothing is observed or recorded."
    : w.on === true ? "Report only: nothing is judged or stopped yet." : "The watcher's switch could not be read.";
  const counted = `${plural(w.outside, "call")} observed writing outside the worktree \u00b7 `
    + `${plural(w.unresolved, "call")} whose shell effects are not classified yet`;
  return [text(state, { color: "contrast-medium" }), text(counted),
    outside.length ? entries(outside) : nothing,
    open.length ? toggle("watcher-open", `Not classified yet (${open.length})`, text("Shell effects are not "
      + "classified yet: every shell command that may write is listed here."), entries(open)) : nothing,
    lost.map((r) => text(r.verdict, { size: "xs", color: "contrast-medium" }))];
}
