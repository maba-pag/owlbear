import { call } from "/assets/ui.mjs";
import { show } from "./state.mjs";

// Reads of the selected Change that go beside its detail: the host works long for them (the whole spend ledger for
// the tool calls, every decision file for the decisions), and no refresh of rows and detail waits for that. A read
// may take 60 s: the host goes on working after a page gives up, so asking again early only queues more.
const readers = [];

// A reader of `/changes/<slug>/<path>`. *described* names what a reply describes (which brief, which pick), so an
// answer that arrives after the detail moved on is not shown under it.
export function beside(path, described = () => "") {
  const asked = new Set();  // the Changes whose read has no answer yet
  let slot = null;  // { key, d, got, of }: the detail asked for last; the answer, an Error or null; what it describes

  async function ask(d, of) {
    const mine = slot, key = d.key;
    mine.d = d;
    asked.add(key);
    const got = await call(`/changes/${encodeURIComponent(d.slug)}/${path}`, { of: d.project, timeout: 60000 })
      .catch((error) => error);
    asked.delete(key);
    if (slot === mine) Object.assign(mine, { got, of: got instanceof Error ? of : described(got) });
    show();  // also for an answer nobody keeps: a read that waited for this one starts with the render
  }

  const reader = {
    // The last answer for *d* that describes *of* (a reply or an Error), or null; asks once per detail the page
    // reads, one read at a time.
    read(d, of = "") {
      if (slot?.key !== d.key) slot = { key: d.key, d: null, got: null, of };
      if (slot.d !== d && !asked.has(d.key) && !d.old) ask(d, of);
      return slot.of === of ? slot.got : null;
    },
    // Nothing of it shows now: its answer goes, one still under way included, and the next look asks afresh.
    drop() {
      slot = null;
      return null;
    },
  };
  readers.push(reader);
  return reader;
}

// The page shows another Change, or none: an answer belongs to the look at a Change.
export function forget() {
  readers.forEach((r) => r.drop());
}
