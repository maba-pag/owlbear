import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";
import { loading } from "/assets/page/loading/loading.mjs";
import { state } from "./state.mjs";
import { casesSection } from "./cases.mjs";
import { looksSection } from "./looks.mjs";
import { proposalsSection } from "./proposals.mjs";
import { retroSection } from "./retro.mjs";
import { spotterSection } from "./spotter.mjs";
import { unread } from "./widgets.mjs";

// The page: the last action's outcome first, then the proposals waiting for the owner, the Spotter, its looks, Retro
// and the Spotter cases. A part that cannot be read says why; the others still show.

function notice() {
  if (!state.notice) return nothing;
  const { state: kind, text } = state.notice;
  return html`<p-inline-notification id="notice" state=${kind} dismiss-button="false"
    heading=${kind === "error" ? "That was not done" : "Done"} description=${text}></p-inline-notification>`;
}

export function view() {
  const d = state.data;
  if (!state.read) return loading();
  if (!d) return html`${notice()}${unread("The Improvement page", state.error)}${looksSection()}`;
  const part = (key, label, render) => d[key] === null
    ? html`<section id=${key}>${unread(label, (d.unread?.[key] ?? []).join("\n"))}</section>` : render(d[key]);
  return html`${notice()}${state.error ? unread("The newest state", state.error) : nothing}
    ${part("proposals", "Retro's proposals", proposalsSection)}${part("spotter", "The Spotter", spotterSection)}
    ${looksSection()}${part("retro", "Retro", retroSection)}${part("cases", "The Spotter cases", casesSection)}`;
}
