import { html, render } from "/assets/lit-html/3.3.3/lit-html.js";
import { begin, changed } from "/assets/page/sending/feedback.mjs";
import { blockedOf, call as host, HostDown, project, Restarted, Slow, shown, token } from "/assets/ui.mjs";
import { loading } from "/assets/page/loading/loading.mjs";
import { button } from "./widgets.mjs";
import { youCount, view, refresh } from "./list.mjs";
import { newChange, unshapeable } from "./shaping.mjs";

const TITLE = document.title;
// A Change: its project's id, then its slug (TD-241)
export const KEY = /^(?:[0-9a-f]{16}\/)?[a-z0-9][a-z0-9-]{0,63}$/;
export const DIALOG = "{ 'aria-haspopup': 'dialog' }";  // PDS's aria property, for a button that opens a dialog
export const REVERT = "Reversing the merge needs a revert you make yourself.";
// Everything the page shows comes from here (TD-264): the list and the detail as last read, the owner's unsent input
// per form (drafts: form key -> its fields), which toggles are open (by their summary), and the notes above.
// unread: the shown projects the last refresh could not read (id -> why), their Changes kept as last read.
// A detail kept as last read is marked `old`; only a read of its own replaces it.
// notRead: why the selected Change's own detail read failed the last time, while its project's list was read; it
// stays on that Change until a read of it succeeds or the selection changes.
// onCards: why the host refused "Mark done" pressed on a card of the list, by Change; it shows by that release look.
export const state = {
  changes: null, detail: null, notes: [], selected: null, started: null, error: null, seen: "",
  stale: false, refused: null, drafts: new Map(), opened: new Set(), doneOpen: false, choosing: false,
  unread: new Map(), onCards: new Map(), notRead: null,
};
// The page's other mutable values, in an object since a module cannot reassign another's binding. ready: whether a
// refresh has applied its result yet; until then #page shows only the loading indicator. chosen: counts the changes
// of selection, so a detail read belongs to the selection that started it, not to a later one of the same Change.
export const page = {
  busy: false, again: false, lastSeen: null, arrived: false, skipped: false, ready: false, chosen: 0,
};

changed(() => show());

export function show() {
  const focused = document.activeElement;
  render(page.ready ? view() : loading(), document.getElementById("page"));
  const why = unshapeable();  // off, too, until #page can show what it opens (its chooser, its launch's result)
  render(button("New Change", newChange, { icon: "add", aria: DIALOG, disabled: !page.ready || Boolean(why),
    title: why || undefined }),
    document.getElementById("header-actions"));
  const modal = [...document.querySelectorAll("p-modal")].some((m) => m.open);
  if (focused?.isConnected && document.activeElement !== focused && !modal) {
    focused.focus({ preventScroll: true });
  }
  document.title = youCount() ? `(${youCount()}) ${TITLE}` : TITLE;
}

// A button that starts work for Change *d* is disabled while its project is blocked, the reason as its title
// (D-01M69C5E28ZM79195VEZZ5NQDV).
export function starts(d) {
  const why = blockedOf(d.project);
  return why ? { disabled: true, title: why } : {};
}

// One call to the project *of* (this page's by default); a Change's own calls name its project.
export function call(path, body, of = project) {
  return host(path, body === undefined ? { of } : { body, of });
}

// The key of a Change in the page: its project's id and slug, so two projects' Changes of one slug stay apart.
export function keyOf(of, slug) {
  return of ? `${of}/${slug}` : slug;
}

export function parts(key) {
  const at = key.indexOf("/");
  return at < 0 ? [project, key] : [key.slice(0, at), key.slice(at + 1)];
}

export function several() {
  return (shown()?.length ?? 0) > 1;
}

export function draft(key, fresh) {
  if (!state.drafts.has(key)) state.drafts.set(key, fresh());
  return state.drafts.get(key);
}

function unreachable(e) {
  if (e instanceof Slow) state.error = e.message;
  else state.error = e instanceof Restarted
    ? html`Delivery restarted at a new address — open the link from chat or <code>owlbear status</code>.`
    : html`Delivery is not running. Start it with <code>owlbear start</code>, then reload this page.`;
  state.stale = true;
  if (state.detail) state.detail.old = true;
  if (page.lastSeen) state.seen = `last seen ${page.lastSeen.toLocaleTimeString()}`;
}

export function failed(e) {
  if (e instanceof HostDown || e instanceof Restarted || e instanceof Slow) unreachable(e);
  else state.error = token ? e.message : "Open the URL the host printed, including #token=…";
  show();
}

export function notify(message) {
  state.error = message;
  show();
}

// The forms the detail shows, as a key: a refusal stays beside them until they change.
export function formsOf(d) {
  const r = d.visual_round, asked = d.checks.filter((c) => c.waiting).map((c) => [c.id, c.url, c.inputs]);
  return JSON.stringify([d.key, d.question?.id, d.question?.options?.map((o) => o.id), d.merge?.head, asked,
    d.brief.version, d.brief.approved, d.pullback?.state, d.paused, r?.number, r?.outcome,
    d.owner_criteria.map((k) => k.id), d.retry?.attempt, d.retry?.head]);
}

// One action of the owner on the shown Change. A refusal goes beside the form that was used (*form*), so it is seen
// where he is looking; the poll keeps it until the forms change, then a definite one moves to the top of its Change
// and stays there until he acts, or opens another (#914). True once the host took it. The clicked control and the
// form show the send (sending/feedback.mjs): an accepted one holds its form for its checkmark before the reread.
// "Mark done" pressed on a card of the list (*card*) keeps a definite refusal by that card's release look instead.
export function send(path, body, d, form = "", card = false) {
  return sendTo(`/changes/${d.slug}${path}`, body, d, form, card);
}

// The same, through a route that names the Change in its body (*url* from the host's root).
export async function sendTo(url, body, d, form = "", card = false) {
  const sending = begin(form);
  if (!sending) return false;  // its control is still sending: one request per click
  try {
    await call(url, body, d.project);
  } catch (e) {
    sending.failed(e);
    if (e instanceof HostDown || e instanceof Restarted) return failed(e) && false;
    if (card) {  // *d* is a list row, without a detail's forms: a timeout says so in the banner
      if (e instanceof Slow) return failed(e) && false;
      state.onCards.set(d.key, e.message);
      show();
      return false;
    }
    if (state.selected !== d.key) return failed(e) && false;  // he opened another Change meanwhile
    const unsure = e instanceof Slow;
    state.refused = { key: d.key, forms: formsOf(d), form, text: unsure ? e.reread : e.message, unsure };
    show();
    document.querySelector("#detail .refused")?.scrollIntoView({ block: "nearest" });
    if (unsure || page.skipped) await refresh();  // it may have been done: what Delivery says now shows which
    return false;
  }
  await sending.done();
  state.refused = null;
  if (form) state.drafts.delete(form);
  document.activeElement?.blur?.();
  await refresh();
  return true;
}
