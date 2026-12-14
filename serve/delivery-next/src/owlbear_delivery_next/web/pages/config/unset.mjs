import { isKnown, nameOf } from "./names.mjs";

const QUESTION = ["This step needs settings no layer sets: ", ". Fill them in on the Settings page."];
const UNSET = ["settings unset: ", "; fill them in on the Settings page"];
const RESUMED = "; its accepted edits ";

function names(keys) {
  return keys.map((key) => isKnown(key) ? nameOf(key) : `${key} (no current Settings row)`).join(", ");
}

function between(text, [start, end]) {
  return text.startsWith(start) && text.endsWith(end) && text.length > start.length + end.length
    ? text.slice(start.length, -end.length).split(", ") : null;
}

export function questionText(q) {
  if (!/^state:[^:]+:settings-unset$/.test(q.cause ?? "")) return q.text;
  const keys = between(q.text, QUESTION);
  return keys ? `This step stopped because no layer set: ${names(keys)}.` : q.text;
}

export function curationReason(reason) {
  const at = reason.indexOf(RESUMED), own = at < 0 ? reason : reason.slice(0, at);
  const suffix = at < 0 ? "" : reason.slice(at);
  const keys = between(own, UNSET);
  if (keys) return `settings were unset: ${names(keys)}${suffix}`;
  if (own === "agents.curator.subagents is unset") return `${nameOf("agents.curator.subagents")} was unset${suffix}`;
  return reason;
}
