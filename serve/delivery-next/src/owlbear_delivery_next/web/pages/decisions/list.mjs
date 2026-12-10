import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";
import { repeat } from "/assets/lit-html/3.3.3/directives/repeat.js";
import { call, defined, here, machineState } from "/assets/ui.mjs";
import { loading } from "/assets/page/loading/loading.mjs";
import { receipts } from "./actions.mjs";
import { detail, open } from "./entry.mjs";
import { scopes, scopesView } from "./overview.mjs";
import { queue } from "./queue.mjs";
import { loadRecovery, recoveryView } from "./recovery.mjs";
import { addressOf, cutOff, filter, linked, readBack, ROOT, sameAddress, STATES, scopeOf, show, state, TAGS, VIEWS,
  wide } from "./state.mjs";
import { field, select } from "./widgets.mjs";

const WHERE = [["all", "This project and Global"], ["project", "This project"], ["global", "Global"],
  ["owlbear", "OwlBear"]];
const SHOWN = [["", "In force and drafts"], ...Object.entries(STATES), ["all", "All, retired included"]];
const ORIGINS = [["", "Any"], ["decided", "decided"], ["approved", "approved"], ["autonomous", "autonomous"]];
const READ = [["", "Any"], ["none", "Not read back"], ["pending", "Waiting to be read back"], ["done", "Read back"]];
const WEEK_HEADS = ["Week of", "Decided", "Approved", "Autonomous", "Recorded", "Still in force",
  "No longer in force"];

function query() {
  const q = new URLSearchParams({ where: filter.where });
  for (const key of ["topic", "origin", "read_back", "text"]) if (filter[key]) q.set(key, filter[key]);
  if (filter.state === "all") q.set("retired", "true");
  else if (filter.state) q.set("state", filter.state);
  return q.toString();
}

let listTurn = 0, unopened = linked;

export async function refresh() {
  const turn = ++listTurn, where = filter.where;
  await loadRecovery();
  if (wide === "") {
    show();
    return scopes.refresh();
  }
  try {
    const list = await call(`${ROOT}/decisions?${query()}`);
    if (turn !== listTurn) return;
    state.loaded = { ...list, address: addressOf(where, list.project) };
    state.error = "";
    state.failed = false;
  } catch (error) {
    if (turn !== listTurn) return;
    state.error = error.message;
    state.failed = true;
  }
  state.listed = true;
  show();
  if (state.opened) await open(state.opened, { again: true });
  await openLinked();
}

// Opens the linked decision once the list is read, in its card, scrolled into view with its heading focused; one the
// filters leave out (a retired one) shows above the list. One that can't be read says why in the page's error notice.
async function openLinked() {
  if (!unopened || !state.loaded?.available) return;
  unopened = "";
  await open(linked, { address: state.loaded.address });
  const card = document.querySelector(`.entry[data-id="${CSS.escape(linked)}"]`);
  const heading = card?.querySelector(".heading");
  if (!heading) return;
  // The heading sits in the accordion's slot, which can't take focus until the accordion is defined and rendered.
  await defined(["p-accordion"]);
  await card.querySelector("p-accordion").componentOnReady();
  if (!heading.isConnected) return;
  card.scrollIntoView({ block: "start" });
  heading.focus();
}

function chose(key) {
  return (value) => {
    filter[key] = value;
    refresh();
  };
}

function filters() {
  const topics = [["", "Any"], ...state.loaded.topics.map((t) => [t, t])];
  if (!topics.some(([t]) => t === filter.topic)) filter.topic = "";
  return html`<section id="filters" class="row" aria-label="Filters">
    ${wide ? nothing : select("Show", WHERE, filter.where, chose("where"))}
    ${select("State", SHOWN, filter.state, chose("state"))}
    ${select("Topic", topics, filter.topic, chose("topic"))}
    ${select("Origin", ORIGINS, filter.origin, chose("origin"))}
    ${select("Read-back", READ, filter.read_back, chose("read_back"))}
    ${field("Search", filter.text, (v) => { filter.text = v; }, { changed: refresh,
      description: "Words in the title or statement; press Enter" })}
  </section>`;
}

function tags(d) {
  return html`<div class="tags">
    <p-tag compact="true" class="scope">${scopeOf(d)}</p-tag>
    <p-tag compact="true" class="origin">${d.origin}</p-tag>
    <p-tag compact="true" variant=${TAGS[d.state]} class="state">${STATES[d.state]}</p-tag>
    ${d.conflict ? html`<p-tag compact="true" variant="error" class="conflict">conflict</p-tag>` : nothing}
    ${d.findings && !d.conflict ? html`<p-tag compact="true" variant="warning">problem</p-tag>` : nothing}
    ${d.read_back === "none" && !d.inherited ? nothing : html`<p-tag compact="true" class="read-back">${readBack(d)}
      </p-tag>`}</div>`;
}

// One decision as PDS's accordion: its heading and statement stay visible, its detail opens below them.
function card(d, address) {
  const opened = state.opened === d.id && state.from === "list" && sameAddress(state.address, address);
  const once = cutOff(d);
  return html`<li class="entry" data-id=${d.id}>
    <p-accordion compact="true" background="surface" .open=${opened} @update=${() => open(d.id, { address })}>
      <div slot="summary" class="summary"><div class="named"><p-heading tag="h3" size="sm" weight="semibold"
        class="heading" tabindex=${d.id === linked ? "-1" : nothing}>${once ? d.statement : d.title}</p-heading>
        ${once ? nothing : html`<p-text class="said" size="sm">${d.statement}</p-text>`}</div>${tags(d)}</div>
      ${opened ? detail() : nothing}
    </p-accordion>
  </li>`;
}

// The scope's decisions recorded per week, newest first, whatever the list's filters say; hidden while the last read
// of the list failed, since the counts shown would be those of an earlier read.
function weeks(rows) {
  const cells = (w) => [w.decided, w.approved, w.autonomous, w.recorded, w.in_force, w.retired];
  return html`<p-table id="weeks" compact="true"><p-text slot="caption">Decisions recorded per week (Monday to Sunday,
    UTC), by origin and state as stored today.</p-text>
    <p-table-head><p-table-head-row>${WEEK_HEADS.map((h, i) => html`<p-table-head-cell class=${i ? "num" : nothing}
      >${h}</p-table-head-cell>`)}</p-table-head-row></p-table-head>
    <p-table-body>${rows.map((w) => html`<p-table-row><p-table-cell>${w.week}</p-table-cell>${cells(w).map((n) =>
      html`<p-table-cell class="num">${n}</p-table-cell>`)}</p-table-row>`)}</p-table-body></p-table>`;
}

function listView(loaded) {
  const rows = loaded.decisions, e = state.entry;
  const apart = e && e.id === linked && state.opened === linked && sameAddress(state.address, loaded.address)
    && !rows.some((d) => d.id === linked);
  const empty = loaded.total ? "No decision matches these filters." : "No decision is recorded yet.";
  return html`<section id="decisions" aria-labelledby="decisions-heading">
    <p-heading size="lg"><h2 id="decisions-heading">Recorded decisions</h2></p-heading>
    ${filters()}
    ${apart ? html`<ul class="entries" id="linked">${card(e, loaded.address)}</ul>` : nothing}
    ${rows.length ? html`<ul class="entries" id="entries">${repeat(rows, (d) => d.id, (d) => card(d, loaded.address))}
      </ul>` : html`<p-text class="empty" color="contrast-medium">${empty}</p-text>`}
  </section>`;
}

// Under All projects, a view of Global or OwlBear opened from the overview says which and leads back to it.
function back() {
  return wide ? html`<p-link-pure id="back" icon="arrow-left" size="sm">
    <a href=${here({ view: "" })}>All projects</a></p-link-pure>` : nothing;
}

export function view() {
  // Nothing else shows before the list is read, or under All projects before the scopes are drawn.
  if (wide === "" ? !scopes.drawn() : !state.listed) return loading();
  const loaded = state.loaded, available = loaded?.available && wide !== "";
  const undecided = machineState()?.undecided ?? [];  // what the machine host's start could not do about decisions
  // The total counts every decision the host reads, which for Global's or OwlBear's view holds the other's too.
  const shown = !available ? "" : wide ? `${VIEWS[wide].name} · ${loaded.decisions.length} shown`
    : `${loaded.decisions.length} of ${loaded.total} shown`;
  document.getElementById("shown").textContent = shown;
  return html`
    ${back()}
    ${recoveryView()}
    <p-inline-notification id="error" state="error" dismiss-button="false" ?hidden=${!state.error && !undecided.length}
      >${state.error}${undecided.map((line) => html`<div class="said">At this start, ${line}.</div>`)}
    </p-inline-notification>
    <p-inline-notification id="unavailable" state="info" heading="Decisions cannot be read" heading-tag="h2"
      dismiss-button="false" ?hidden=${!loaded || available}>${loaded && !available ? loaded.reason : ""}
    </p-inline-notification>
    ${receipts()}
    ${available ? queue() : nothing}
    ${available && !state.failed && loaded.weeks ? weeks(loaded.weeks) : nothing}
    ${available ? listView(loaded) : nothing}
    ${wide === "" ? scopesView() : nothing}`;
}
