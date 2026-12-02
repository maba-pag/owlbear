import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";
import { live } from "/assets/lit-html/3.3.3/directives/live.js";
import { control, press } from "/assets/page/sending/feedback.mjs";
import { state, show, draft } from "./state.mjs";

// A toggle whose open state survives every render, kept under *key*: its summary, unless that changes as it runs.
// Opening or folding it renders the page, so what shows only while it is open is read at once.
export function toggle(key, summary, ...children) {
  const toggled = (e) => {
    if (e.target.open === state.opened.has(key)) return;
    if (e.target.open) state.opened.add(key);
    else state.opened.delete(key);
    show();
  };
  return html`<details .open=${state.opened.has(key)} @toggle=${toggled}><summary>${summary}</summary>
    ${children}</details>`;
}

export function disclosure(summary, ...children) {
  return toggle(summary, summary, ...children);
}

// A button whose click may send to Delivery: the send shows on it (sending/feedback.mjs). *id* names its action when
// its label changes with the data, so a send's feedback stays on the action it was for.
export function button(label, onclick, { icon, variant, aria, busy = false, disabled = false, title, keys, cls,
  id } = {}) {
  return html`<p-button type="button" compact="true" variant=${variant ?? nothing} aria=${aria ?? nothing}
    title=${title ?? nothing} aria-keyshortcuts=${keys ?? nothing} class=${cls ?? nothing}
    ${control(id ?? label, label, { icon, busy, disabled })} @click=${press(onclick)}></p-button>`;
}

export function external(label, href) {
  let web = false;
  try {
    web = ["http:", "https:"].includes(new URL(href).protocol);
  } catch {
    web = false;
  }
  if (!web) return html`<p-text>${label}</p-text>`;
  return html`<p-link-pure icon="external"><a href=${href} target="_blank" rel="noopener">${label}</a></p-link-pure>`;
}

// A text field bound to the draft field *name* of form *key*.
export function field(key, name, label, rows = "2") {
  const d = draft(key, () => ({})), keep = (e) => { d[name] = e.target.value ?? ""; };
  return html`<p-textarea label=${label} rows=${rows} .value=${live(d[name] ?? "")} @input=${keep}
    @change=${keep}></p-textarea>`;
}

// Radio choices bound to the draft field *name* of form *key*; re-rendering never changes the choice, and a choice
// the data no longer offers is dropped, so nothing unseen is sent. An option with an *effect* says what picking it does.
export function choice(key, name, label, options) {
  const d = draft(key, () => ({})), pick = (v) => { d[name] = v; show(); };
  if (d[name] !== undefined && !options.some((o) => o.id === d[name])) delete d[name];
  return html`<p-radio-group name=${`${key}-${name}`} label=${label} .value=${live(d[name] ?? "")}
    @change=${(e) => pick(e.target.value)}>${options.map((o) => o.effect
    ? html`<p-radio-group-option value=${o.id}><span slot="label">${effected(o)}</span></p-radio-group-option>`
    : html`<p-radio-group-option value=${o.id} label=${o.label}></p-radio-group-option>`)}</p-radio-group>`;
}

// An option's name and, once, what picking it does.
export function effected(o) {
  return html`<strong>${o.label}</strong> — ${o.effect}`;
}

export function tick(label, checked, flipped) {
  const flip = (e) => flipped(e.target.checked === true);
  return html`<p-checkbox label=${label} .checked=${live(checked)} @change=${flip}></p-checkbox>`;
}

export function hd(level, title, size, { tabindex } = {}) {
  const t = { 2: html`<h2 tabindex=${tabindex ?? nothing}>${title}</h2>`, 3: html`<h3>${title}</h3>`,
    4: html`<h4>${title}</h4>`, 5: html`<h5>${title}</h5>` }[level];
  return html`<p-heading size=${size}>${t}</p-heading>`;
}

export function text(value, { size, weight, color, tag, cls } = {}) {
  return html`<p-text size=${size ?? nothing} weight=${weight ?? nothing} color=${color ?? nothing}
    tag=${tag ?? nothing} class=${cls ?? nothing}>${value}</p-text>`;
}

export function list(items, ordered = false) {
  const lis = items.map((i) => html`<li>${i}</li>`);
  return ordered ? html`<ol>${lis}</ol>` : html`<ul>${lis}</ul>`;
}

export function row(...children) {
  return html`<div class="row">${children}</div>`;
}

// Something the owner acts on: a framed panel; the status line above already says it is his turn.
export function panel(title, form, ...children) {
  const refused = state.refused?.form === form && form ? refusal(state.refused.text, state.refused.unsure)
    : nothing;
  return html`<section class="panel act" data-form=${form || nothing}>${hd(3, title, "md")}${children}${refused}
    </section>`;
}

// What Delivery knows about the Change: a plain section under a rule.
export function info(title, ...children) {
  return html`<section class="info">${hd(3, title, "md")}${children}</section>`;
}

export function notice(kind, title, ...lines) {
  return html`<p-inline-notification state=${kind} heading=${title} heading-tag="h3" description=${lines.join(" ")}
    dismiss-button="false"></p-inline-notification>`;
}

// An action Delivery refused, or one it did not answer in time (*unsure*): that one may have been done.
export function refusal(said, unsure = false) {
  const [kind, title] = unsure ? ["warning", "Not confirmed"] : ["error", "Not done"];
  return html`<div class="refused">${notice(kind, title, said)}</div>`;
}

export function meta(value, cls = "meta") {
  return html`<span class=${cls}>${value}</span>`;
}
