import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";
import { settingsWait } from "/assets/ui.mjs";
import { questionText } from "/assets/page/config/unset.mjs";
import { DIALOG, REVERT, state, show, draft, notify, send, starts } from "./state.mjs";
import {
  button, external, field, choice, effected, tick, toggle, hd, text, list, row, panel, info, refusal,
} from "./widgets.mjs";
import { taskRounds } from "./progress.mjs";

// A worker's question (TD-461): the owner says how his answer bears on the approved brief; a clarification is his
// intent in at most two lines, confirmed by him, which becomes a decision of this Change.
const CLASSES = [
  { id: "event", label: "It only settles how the work goes on" },
  { id: "clarification", label: "It clarifies what the brief means: it becomes a decision of this Change" },
  { id: "brief_change", label: "It changes the approved brief: Delivery amends it and asks you only about more "
    + "than your answer says" },
];

function classed(q, mine) {
  if (!q.ordinary) return {};
  // The option the worker would take itself, picked with no words and no class: the choice stays the worker's.
  const bare = mine.option === "autonomous" && !(mine.text ?? "").trim();
  if (!mine.kind && bare) return { kind: "event" };
  if (!mine.kind) return notify("Choose how your answer bears on the brief.");
  if (mine.kind !== "clarification") return { kind: mine.kind };
  const statement = (mine.statement ?? "").trim();
  if (!statement || statement.split("\n").length > 2 || mine.confirmed !== true) {
    return notify("Write your intent in at most two lines and confirm it.");
  }
  return { kind: mine.kind, statement, confirmed: true };
}

// #791: an answer that reached Delivery but settled nothing stays beside its question, with why, until one applies;
// every form that asks a question shows it.
export function droppedLine(q) {
  const e = q.dropped;
  return e ? refusal(`Your answer at ${new Date(e.at).toLocaleTimeString()} was not applied: ${e.reason}`) : nothing;
}

function repairPatch(diff, label = "The repair patch") {
  return diff ? html`<pre class="repair-diff" tabindex="0" aria-label=${label}>${diff}</pre>` : nothing;
}

// A question saved with a headline reads in this order: the headline, its labelled parts, the evidence the owner
// decides with, the options with what each pick does, its details, complete and folded closed, with an approval's
// whole patch, then the answer controls. One saved before headlines reads from its text as before. A form may show a
// part richer than its saved text through *part*, which returns nothing to keep the saved text.
export function ordered(q, key, { evidence = nothing, options = nothing, controls = nothing, cls = "recorded",
  part = () => nothing }) {
  const details = q.details || q.diff;
  return [text(q.headline, { weight: "semibold", cls }), droppedLine(q),
    q.parts.map((p) => {
      const rich = part(p);
      return rich === nothing ? text(html`<strong>${p.label}:</strong> ${p.text}`, { cls: "recorded" }) : rich;
    }),
    evidence, options,
    details ? toggle(`${key}:details`, "Details", q.details ? text(q.details, { cls: "recorded" }) : nothing,
      repairPatch(q.diff, q.diff_label)) : nothing,
    controls];
}

// The options by their short names, each with what picking it does; one saved without them keeps its whole label.
export function picks(q) {
  return q.options.map((o) => (o.short ? { id: o.id, label: o.short, effect: o.effect } : o));
}

// The options of a form whose own controls answer: each with what a pick does, read before the controls.
export function effects(q) {
  return q.options.length ? list(picks(q).map((o) => (o.effect ? effected(o) : o.label))) : nothing;
}

// *evidence* is what the owner decides with, such as a visual round's pictures; it shows only with a headline.
export function questionForm(q, d, evidence = nothing) {
  const key = `${d.key}:question:${q.id}`, mine = draft(key, () => ({}));
  if (mine.option !== undefined && !q.options.some((o) => o.id === mine.option)) delete mine.option;  // withdrawn
  const answer = async () => {
    const picked = q.options.some((o) => o.id === mine.option) ? mine.option : null, words = mine.text ?? "";
    const said = classed(q, mine);
    if (!said) return;
    const chosen = q.options.find((o) => o.id === picked), told = chosen && consequence(chosen, d, q);
    if (told && !(await ask(told))) return;
    send("/answers", { question: q.id, option: picked, text: words, ...said }, d, key);
  };
  const clarifying = q.ordinary && mine.kind === "clarification";
  const confirm = (on) => { mine.confirmed = on; show(); };
  const cls = q.diff_label ? "recorded configuration-question" : "recorded";
  const controls = [field(key, "text", "Your answer in words"),
    q.ordinary ? choice(key, "kind", "How your answer bears on the brief", CLASSES) : nothing,
    clarifying ? field(key, "statement", "Your intent, as this Change's decision records it (at most two lines)")
      : nothing,
    clarifying ? tick("This statement is my intent", mine.confirmed === true, confirm) : nothing,
    button("Answer", answer, starts(d))];
  if (q.headline) {
    const options = q.options.length ? choice(key, "option", "Choose an option", picks(q)) : nothing;
    return panel(`Question ${q.id}`, key, ...ordered(q, key, { evidence, options, controls, cls }));
  }
  return panel(`Question ${q.id}`, key, text(questionText(q), { weight: "semibold", cls }), droppedLine(q),
    repairPatch(q.diff, q.diff_label),
    q.options.length ? choice(key, "option", "Choose an option", q.options) : nothing,
    ...controls);
}

// The owner's choice after the final review's last round (TD-217): the plan tasks to rebuild, those with an open
// finding ticked for him; with none ticked the work is accepted as done. A kept task that shares changed files with a
// ticked one may depend on it: said beside it, above the button and in the confirmation.
export function retryForm(q, r, d) {
  const key = `${d.key}:retry:${q.id}:${r.attempt}:${r.head}`;
  const mine = draft(key, () => ({ ticked: r.tasks.filter((t) => t.ticked).map((t) => t.id) }));
  const ticked = () => r.tasks.filter((t) => mine.ticked.includes(t.id)).map((t) => t.id);
  const risks = () => {
    const on = new Set(ticked());
    return r.tasks.filter((t) => !on.has(t.id)).map((t) => [t, t.shares.filter((x) => on.has(x))])
      .filter(([, hit]) => hit.length).map(([t, hit]) => `${t.id} may depend on ${hit.join(", ")}: they share `
        + "changed files");
  };
  const said = risks(), n = ticked().length;
  const flip = (id) => (on) => {
    mine.ticked = on ? [...new Set([...mine.ticked, id])] : mine.ticked.filter((x) => x !== id);
    show();
  };
  const decide = async () => {
    const picked = ticked(), why = risks();
    const titled = picked.map((id) => `${id}: ${r.tasks.find((t) => t.id === id).title}`);
    const sure = await ask(picked.length ? {
      title: `Rebuild ${picked.length} task${picked.length > 1 ? "s" : ""}?`, yes: "Rebuild", no: "Back to the tasks",
      now: "Delivery undoes the work of these tasks and their repairs in one commit on the branch; the rejected head "
        + "stays archived on a branch:", items: [...titled, ...why.map((s) => `Kept: ${s}`)],
      then: "Fresh builders build them again in plan order, each reviewed in its own rounds; the last one also runs "
        + "every other task's checks. The final review then looks at the result once more. This uses AI credits.",
      after: "An approval to merge no longer counts.",
      instead: "The question stays open.",
    } : {
      title: "Accept as done?", yes: "Accept as done", no: "Back to the tasks",
      now: r.unmet.length
        ? "The final review completes. Its remaining findings report these criteria unmet; you accept them as "
          + "they are, as your decision:"
        : "The final review completes; its remaining findings are recorded as accepted by you. None of them names "
          + "an acceptance criterion.",
      items: r.unmet,
      then: `Delivery publishes the Change. ${merging(d)}.`,
      instead: "The question stays open.",
    });
    if (sure) {
      const body = picked.length ? { option: "rebuild", tasks: picked, attempt: r.attempt, head: r.head }
        : { option: "accept" };
      send("/answers", { question: q.id, ...body }, d, key);
    }
  };
  const replan = async () => {
    const option = mine.from;
    if (!option) return notify("Choose where planning starts from: the existing code or a clean state.");
    if (await ask({
      title: "Plan again from the brief?", yes: "Plan again", no: "Back to the options",
      now: option === "clean" ? "Delivery undoes the Change's work in one commit, so the branch holds the target's "
        + "code again; the rejected head stays archived on a branch." : "The code stays as it is.",
      then: "The planner makes a new plan from the brief and the challenger checks it; the new plan's tasks replace "
        + "the old ones, and the final review counts its rounds anew. This uses AI credits.",
      after: "An approval to merge no longer counts.",
      instead: "The question stays open.",
    })) send("/answers", { question: q.id, option }, d, key);
  };
  const evidence = [hd(4, "Plan tasks to rebuild", "sm"),
    r.tasks.map((t) => html`${tick(`${t.id}: ${t.title}`, mine.ticked.includes(t.id), flip(t.id))}
      ${taskRounds(t.id, d, " (rebuild list)")}
      ${text(said.find((s) => s.startsWith(`${t.id} `)) ?? "", { size: "xs" })}`),
    html`<div>${said.map((s) => text(s, { size: "xs", weight: "semibold" }))}</div>`];
  const controls = [row(button(n ? `Rebuild ${n} task${n > 1 ? "s" : ""}` : "Accept as done", decide,
      { icon: "check", aria: DIALOG, ...starts(d) }),
      button("Another round", () => send("/answers", { question: q.id, option: "another" }, d, key),
        { variant: "secondary", ...starts(d) })),
    choice(key, "from", "Plan again from the brief, starting from", [
      { id: "replan", label: "the existing code" },
      { id: "clean", label: "a clean state: the Change's work undone" },
    ]),
    button("Plan again from the brief", replan, { variant: "secondary", aria: DIALOG, ...starts(d) })];
  if (q.headline) {
    return panel(`Question ${q.id}`, key, ...ordered(q, key, { evidence, options: effects(q), controls }));
  }
  return panel(`Question ${q.id}`, key, text(q.text, { weight: "semibold", cls: "recorded" }), droppedLine(q),
    ...evidence, ...controls);
}

// TD-185: what an answer to a brief amendment's question sets off; reshaping and stopping say it as below.
const APPLIED = "Evidence it touches no longer counts: the stopped work resumes on the new version (an approved change "
  + "replans its task with the whole plan in view), and the final review and the checks it affects run again before "
  + "merge. This uses AI credits.";
const AMENDING = {
  yes: { now: "The amendment applies as a new brief version, as approved by you; earlier versions stay unchanged.",
    then: APPLIED, after: "You can object to it later on the Brief panel; a revert makes another new version." },
  "accept-unreviewed": { now: "The wording no challenge round reviewed applies as a new brief version, as approved "
    + "by you; earlier versions stay unchanged.", then: APPLIED,
  after: "You can object to it later on the Brief panel; a revert makes another new version." },
  within: { now: "The amendment is declined and stays listed with your reason, your answer in words.",
    then: "The stopped work goes on within the approved brief, with your reason.", after: "The brief is unchanged." },
  revert: { now: "Delivery prepares a new brief version that undoes the amendment exactly, and a challenger "
    + "judges it.",
    then: "It applies as approved by you, unless it says more than undoing the amendment: then you are asked about "
      + "that part. The paused work resumes on it.",
  after: "The amendment stays in the record; merged or published work can't be undone." },
  keep: { now: "The amendment stays applied.", then: "The paused work goes on.",
    after: "You can object to it again on the Brief panel." },
};

// The confirmation of abandoning Change *d*, as a question's abandon option asks it; the detail header's Abandon
// replaces only what declining leaves.
export function abandoning(d) {
  return { title: "Abandon this Change?", yes: "Abandon", no: "Keep the Change", destructive: true,
    now: "The Change ends here and is marked abandoned. There is no restore.",
    then: `Delivery closes ${d.pr ? `pull request #${d.pr}` : "its pull request if one is open"}, saves work only `
      + "the worktree holds, and removes the worktree. Branches are kept.",
    after: "The branch and the saved work stay for reference; start a new Change to try again.",
    instead: "The question stays open and the Change waits for your answer." };
}

// What an answer sets off when it is more than going on: ending the Change, passing over a finding, going back.
function consequence(o, d, q) {
  const choices = { yes: o.label, no: "Back to the options", instead: "Choose another option." };
  if (q?.amendment && AMENDING[o.id]) return { ...choices, title: `${o.label}?`, ...AMENDING[o.id] };
  if (o.next === "abandon") return abandoning(d);
  if (o.next === "done") {
    return { ...choices, title: `${o.label}?`,
      now: "What this question raised stays as it is; nothing is sent back to be fixed.",
      then: "Delivery goes on with the next step by itself.",
      after: "Pause at any time; a pause takes effect after the running step." };
  }
  if (o.id === "drop") {
    return { ...choices, title: "Drop this finding?",
      now: "The finding is not fixed. Your note in words tells later reviewers why.",
      then: "Delivery asks about the next disputed finding, or goes on without this one." };
  }
  if (o.next === "accept") {
    return { ...choices, title: `${o.label}?`,
      now: "Delivery cannot prove which model produced this result; you take it as it is. Its verdict still "
        + "applies, including any repair it asks for.",
      then: "Delivery goes on from this result." };
  }
  if (o.next === "shape") {
    return { ...choices, title: "Go back to the brief?",
      now: "The Change returns to its brief. Work already done is kept for now.",
      then: "Nothing runs until you revise the brief, in a new chat from the brief here or in the shaping chat, "
        + "and approve the new version here.",
      after: "The new brief decides which work is kept or redone." };
  }
  if (o.next === "plan") {
    return { ...choices, title: "Plan again?",
      now: "The Change returns to planning. Work already done is kept.",
      then: "The planner makes a new plan from the brief and the challenger checks it; this uses AI credits." };
  }
  return null;
}

// The project's merge setting is three-way: true asks before merging, false merges by itself, and null is not set
// yet. The Settings page shows the same choice as on/off in pages/config/cells.mjs and layers.mjs; this page keeps
// the unset case apart rather than reading it as false.
export function mergeSetting(d) {
  return d.asks_merge === true ? "ask" : d.asks_merge === false ? "auto" : "unset";
}

// How the Change ends once every gate passed: the project's merge setting decides.
export function merging(d) {
  const mode = mergeSetting(d);
  if (mode === "ask") return "Delivery asks you before merging";
  if (mode === "auto") return "Delivery merges by itself once every check passes";
  return "Delivery does not merge until the merge setting is chosen on the Settings page";
}

// What an automatic merge sets off, told at the owner's last gate before it. Only for mergeSetting "auto".
export function finale(d) {
  const pr = d.pr ? `pull request #${d.pr}` : "the pull request";
  return `Delivery merges ${pr} into ${d.target} by itself once its checks pass, `
    + `${d.deletes_branch ? "deletes the branch, " : ""}removes the worktree after saving work only it holds, and `
    + `updates your local ${d.target} if that is safe.`;
}

// Withdraw one of the owner's visual criteria (TD-79), after he confirms what that ends; *form* is the form it sits in.
export function withdrawing(id, said, d, form = "") {
  return async () => {
    const stop = await ask({
      title: `Stop checking ${id}?`, yes: "Stop checking", no: "Keep it", destructive: true,
      now: `“${said}” is no longer checked in later visual rounds; it stays in this Change's history.`,
      after: "There is no restore. A comment on a later Fail adds a new criterion.",
      instead: "Every later visual round keeps checking it.",
    });
    if (stop) send(`/criteria/${encodeURIComponent(id)}/withdraw`, {}, d, form);
  };
}

export function criteriaPanel(d) {
  return info("Your visual criteria", text("Every later visual round checks these until you withdraw them."),
    d.owner_criteria.map((k) => row(text(`${k.id}: ${k.text}`),
      button("Withdraw", withdrawing(k.id, k.text, d),
        { variant: "secondary", aria: DIALOG, id: `withdraw:${k.id}` }))));
}

export function checkForm(check, d) {
  const key = `${d.key}:check:${check.id}:${JSON.stringify(check.inputs)}`, mine = draft(key, () => ({}));
  const result = (passed) => ({ check: check.id, passed, note: mine.note ?? "", inputs: check.inputs });
  const last = mergeSetting(d) === "auto" && d.checks.every((c) => c.id === check.id || c.passed === true);
  const passed = async () => {
    const body = result(true);
    if (last && !(await ask({
      title: `Pass ${check.id}, the last step before merging?`, yes: "Pass and merge", no: "Not yet",
      now: `${check.id} is recorded as passed.`,
      then: `It is the last check. ${finale(d)}`,
      after: REVERT,
      instead: "Nothing merges; the check stays open.",
    }))) return;
    send("/check-results", body, d, key);
  };
  const failedCheck = async () => {
    const why = (mine.note ?? "").trim(), body = result(false);
    if (!why) return notify("Say what failed: the builder gets it as the fix task.");
    if (await ask({
      title: `Report ${check.id} as failed?`, yes: "Send to the builder", no: "Keep checking",
      now: "The builder gets this fix task:", items: [why],
      then: "Delivery fixes it, reviews the fix and prepares the check again; this uses AI credits. Then it asks you "
        + "to check again.",
      after: "Delivery can't take back the failed result or the AI credits already used.",
      instead: "The check stays open; you can still mark it passed.",
    })) send("/check-results", body, d, key);
  };
  return panel(`Your check ${check.id}`, key, list(check.steps, true),
    check.expect ? text(`Expected: ${check.expect}`, { weight: "semibold" }) : nothing,
    check.url ? row(external("Open the preview", check.url),
      text(check.url, { size: "xs", color: "contrast-medium", tag: "span" })) : nothing,
    field(key, "note", "What failed (needed for Failed; the builder gets it as the fix task)"),
    row(button("Passed", passed, { icon: "check", aria: last ? DIALOG : undefined, ...starts(d) }),
      button("Failed", failedCheck, { variant: "secondary", icon: "close", aria: DIALOG, ...starts(d) })));
}

const CHECKED = { passed: "success", success: "success", failed: "error", failure: "error", error: "error" };

export function mergeForm(m, d) {
  const head = m.head.slice(0, 7), key = `${d.key}:merge:${m.head}`;
  const approve = async () => {
    const sure = await ask({
      title: `Merge pull request #${m.pr} at ${head}?`, yes: "Merge", no: "Not now",
      now: `Delivery merges exactly ${head} into ${d.target} (${m.method}). If the pull request gets a new head `
        + "first, this approval no longer counts.",
      then: `It checks the gates once more, merges, ${d.deletes_branch ? "deletes the branch, " : ""}removes the `
        + `worktree after saving work only it holds, and updates your local ${d.target} if that is safe.`,
      after: `The change is on ${d.target}; reversing it needs a revert you make yourself.`,
      instead: "Nothing merges. The pull request stays open; comments on it come back to Delivery as work.",
    });
    if (sure) send("/merge-consent", { head: m.head }, d, key);
  };
  return panel(`Merge PR #${m.pr}`, key,
    text(`Delivery merges this exact head (${m.method}) once you approve it; a new head needs a fresh approval.`),
    row(external(`PR #${m.pr}`, m.url), external("Diff summary", m.diff)),
    m.void ? text(`Changed since ${m.void.slice(0, 7)}: ${m.delta}`, { color: "error" }) : nothing,
    text("Checks at this head", { size: "xs", weight: "semibold" }),
    m.checks.length ? row(m.checks.map((c) => html`<p-tag variant=${CHECKED[c.state] ?? "secondary"}
      compact="true">${c.name}: ${c.state}</p-tag>`)) : text("No checks reported", { size: "xs",
      color: "contrast-medium" }),
    text(`Head ${m.head}`, { size: "xs", color: "contrast-medium" }),
    button(`Approve merging ${head}`, approve, { icon: "check", aria: DIALOG, ...starts(d) }));
}

export function restartButton(d) {
  const restart = async () => {
    const sure = await ask({
      title: "Restart the final review loop?", yes: "Restart", no: "Keep it",
      now: "A fresh final review starts at round 1 and reviews the whole Change; this uses AI credits.",
      then: "Its findings go to a builder as before, under the same round rules.",
      after: "The earlier rounds stay in this Change's history. An open question about them closes, and an approval "
        + "to merge no longer counts.",
      instead: "The review loop goes on as it is.",
    });
    if (sure) send("/restart-review", {}, d);
  };
  return button("Restart review loop", restart, { variant: "secondary", icon: "refresh", aria: DIALOG, ...starts(d) });
}

// A notice's action: a button in its text, since the notice's own action button cannot show a send's checkmark.
function noteAction(label, onclick) {
  const control = button(label, onclick, { variant: "secondary", icon: "refresh", aria: DIALOG });
  return html`<div class="note-action">${control}</div>`;
}

export function pullbackNote(p, d) {
  const behind = p.state === "behind", title = `Pull-back: ${p.state}`;
  const pull = async () => {
    const sure = await ask({
      title: `Update your local ${d.target}?`, yes: "Update", no: "Leave it",
      now: `Delivery tries to update your local ${d.target} from the merged branch. If it replays local commits, `
        + "their IDs change.",
      then: "If local changes touch the same files, the update stops and says why.",
      after: "Delivery can't undo a successful update. To go back, restore the previous local branch tip in Git.",
      instead: `Your local ${d.target} stays behind; Pull stays here.`,
    });
    if (sure) send("/pull", {}, d);
  };
  return html`<p-inline-notification state=${behind ? "warning" : "success"} heading=${title} heading-tag="h3"
    dismiss-button="false">${p.reason || ""}${behind ? noteAction("Pull", pull) : nothing}</p-inline-notification>`;
}

const ANOTHER = "Run one more challenge round";  // the plan challenge's extra round (plan_rounds.ANOTHER)
const RERUN = "Done: run the step again";
const RERUN_ACTION = "Run the step again";  // a stop's action that is only the rerun (asking.RERUN)
// Beside a record that still holds, the owner's pause (d.reading.resume): his own control, never a step after the
// record's action.
export const LIFTS = "Resume lifts only your pause";

// What the owner must do for the reading *r*: where settings withhold the shown stop's rerun (*r.settings*), setting
// them first, then the stop's own items (what it names first, then its action) as one sentence; nothing beyond a stop
// whose one saved reason says so already.
export function todoOf(r) {
  const s = r.settings, todo = r.do ?? [];
  if (s?.said) return [];
  const first = !s ? [] : [s.reason ? "Fix the settings on the Settings page"
    : `Set the ${s.count} unset setting${s.count === 1 ? "" : "s"} on the Settings page`];
  return [...first, ...todo].map((t, i) => (i && /^[A-Z][a-z]/.test(t) ? `${t[0].toLowerCase()}${t.slice(1)}` : t));
}

// A usage gate held apart whose question shows: the question reads why and holds the choice; it follows the notice,
// before the gate's evidence.
export const asking = (d) => d.reading?.record === "gate" && Boolean(d.reading.apart && d.question);

// The rerun of a gate's question as that question names it: its short name where it has a headline.
function retryOf(q) {
  const o = q?.options.find((x) => x.next === "retry");
  return o && ((q.headline && o.short) || o.label);
}

// A sentence as the notice reads it: one with no closing mark gets a full stop.
const ended = (said) => (/[.!?]$/.test(said.trimEnd()) ? said : `${said}.`);

// Which pauses the rerun step waits for, as the host schedules it: a cleanup neither; any other step this Change's,
// and Delivery's unless it passes that pause (*d.recovery.passes*: the brief challenge he asked for, the draft's
// capture).
function pauses(d) {
  const cleanup = d.step === "cleanup";
  return { cleanup, mine: !cleanup && d.paused, delivery: !cleanup && !d.recovery?.passes };
}

// Why the settings withholding the rerun can't be read, less what the banner above already says whole
// (d.settings_fault): the diagnostic shows once in the detail. The machine's read of the same Global layer wraps the
// banner's error (machine_settings.shared_values): said there only; a distinct machine error stays.
function unreadable(d) {
  const reason = d.recovery?.settings.reason ?? "", fault = d.settings_fault;
  if (!reason || !fault) return reason;
  const rest = reason === fault ? "" : reason.startsWith(`${fault}; `) ? reason.slice(fault.length + 2) : null;
  if (rest === null) return reason;
  const kept = rest.includes(fault) ? "" : rest;
  return `as shown above${kept ? `; ${kept}` : ""}`;
}

// What pressing the shown stop's action does, from what it offers (d.reading.offered), or that it offers no rerun
// and what it offers instead; never a consequence its record does not hold. Its conditions are the dialog's. Beside a
// blocker (*earlier*), the blocker shown offers no rerun: the action offered clears the earlier stop only. A rerun
// that waits on the settings follows what to do first, which names them: it says only that none is offered till then.
function offers(d, offered, earlier) {
  const { cleanup, mine, delivery } = pauses(d);
  const later = cleanup ? ", even while this Change or Delivery is paused"
    : `${mine ? ", once you resume this Change" : ""}${delivery ? "; while Delivery is paused, it waits for Resume"
      : ", even while Delivery is paused"}`;
  const step = cleanup ? "the cleanup" : `the ${d.step} step`;
  return {
    rerun: `Pressing \u201c${RERUN}\u201d clears this stop, and Delivery runs ${step} again on its next pass${later}.`,
    "another-round": `Pressing \u201c${ANOTHER}\u201d clears this stop, and Delivery challenges the revised plan once `
      + "more on its next pass; while this Change or Delivery is paused, the round waits for Resume.",
    settings: `No rerun is offered until then${d.recovery?.settings.reason
      ? `: the settings can't be read (${unreadable(d)})` : ""}.`,
    inventory: `No rerun is offered: an unchanged rerun cannot resolve this stop${d.paused
      ? "; you can leave the Change paused or abandon it" : ""}.`,
    liveness: earlier ? "This blocker offers no rerun: it clears by itself once the host sees none of the processes."
      : "No rerun is offered: this stop clears by itself once the host sees none of the processes.",
    "usage-gate": retryOf(d.question) && !asking(d) ? `Its question below offers \u201c${retryOf(d.question)}\u201d.`
      : "",
  }[offered] ?? "";
}

// The stop beside a blocker that the owner may clear: what pressing its action clears, and what must still happen
// before work runs; with its rerun withheld for the settings (*wait*), why and what to do instead.
function beside(d, action, wait) {
  const asked = `An earlier stop asked: ${action}.`;
  if (wait) return `${asked} No rerun of it is offered yet: ${wait}.`;
  const { mine, delivery } = pauses(d);
  return `${asked} Pressing \u201c${action === ANOTHER ? action : RERUN}\u201d clears only that earlier stop. `
    + `Nothing runs until this blocker clears${mine ? " and you resume this Change" : ""}${delivery
      ? "; while Delivery is paused, also until you resume it" : ""}.`;
}

// The shown stop (#754), in the page's one order: what the owner must do, why, what pressing each offered action
// does, with its control, then its evidence, folded closed. *d.reading* is the stop shown, *d.recovery* the stop he
// may clear, as a paused Change's line describes its pause; beside a blocker, that rerun is the earlier stop's. Unset
// settings withhold the action (D-01M61SBWK4VE4MNTD35TR0VPS8). *asked*: a usage gate's question panel, as it is,
// grouped after the notice and before the gate's evidence.
export function stopNotice(d, asked = nothing) {
  const r = d.reading ?? {}, rec = d.recovery, shown = Boolean(r.record);
  const action = rec?.action, another = action === ANOTHER;
  // what keeps the rerun from starting: the unreadable settings in full, else how many are unset (never their keys)
  const wait = !rec?.unset ? "" : !rec.settings.reason ? `${settingsWait(rec.settings.count)} to run the step again`
    : rec.settings.reason === unreadable(d) ? rec.unset
    : `the settings can't be read (${unreadable(d)}); fix them on the Settings page to run the step again`;
  const held = !rec || wait;  // no stop he may clear, or its rerun waits on the settings: no action
  // a gate that asks: its question, right below, reads why and holds the choice
  const todo = asking(d) ? [`Answer question ${d.question.id} below`] : shown ? todoOf(r) : [action];
  const why = !shown ? rec.reason : asking(d) ? "" : r.why;
  const earlier = Boolean(rec?.earlier);
  const paused = r.resume ? ` ${LIFTS}, not this stop.` : "";
  // what to do, why and each choice, each its own paragraph; a reason in paragraphs (#1220) keeps them
  const told = todo.length ? html`<p class="todo">What to do: ${todo.join(", then ")}.${paused}</p> `
    : paused ? html`<p class="todo">${paused.trim()}</p> ` : nothing;
  const parts = [why ? ended(why) : "", offers(d, r.offered, earlier), earlier ? beside(d, action, wait) : ""];
  const said = html`<div class="stop-said">${told}${parts.filter(Boolean).map((p) => html`<p>${p}</p> `)}</div>`;
  const runs = another ? "Delivery runs one more challenge round on its next pass. Existing pauses stay in force: "
    + "while this Change or Delivery is paused, the round waits for Resume."
    : d.step === "cleanup" ? "Delivery runs the cleanup again on its next pass, even while paused. If the cause is "
    + "still there, the step stops again."
    : `Delivery runs the ${d.step} step again on its next pass${d.paused ? ", once you resume this Change" : ""}. `
    + `${pauses(d).delivery ? "While Delivery is paused, the step waits for Resume." : "It runs even while Delivery "
      + "is paused."} If the cause is still there, the step stops again.`;
  // what pressing it confirms: what the cleared stop asked first, else its own action; a stop whose action is the
  // rerun itself asked nothing he could have done already
  const which = earlier ? "earlier " : "";
  const confirmed = rec?.first ? `The ${which}stop clears: you confirm you did what it asked first (${rec.first}).`
    : action === RERUN_ACTION ? `The ${which}stop clears, and its step is queued to run again.`
    : `The ${which}stop clears: you confirm you did what it asked (${action}).`;
  const clear = async () => {
    const sure = await ask({
      title: another ? `${action}?` : "Run the stopped step again?",
      yes: another ? action : "Run it again", no: "Keep it stopped",
      now: another ? `The ${which}stop clears, and the revised plan is challenged once more.` : confirmed,
      then: earlier ? `The blocker shown still holds: nothing runs until it clears. Then ${runs}` : runs,
      after: "A step that runs an agent uses AI credits. You can pause afterwards: that takes effect once the running "
        + "step ends and doesn't undo what it did.",
      instead: "The Change stays stopped; Pause and your other controls still work.",
    });
    if (!sure || !(await send("/recovery", { action, at: rec.at }, d))
      || state.selected !== d.key) return;
    state.started = { text: another ? "Recovery accepted: one more plan challenge round. Existing pauses are kept."
      : "Recovery accepted: Delivery reruns the step when it can run. Existing pauses are kept." };
    show();
  };
  const alert = html`<p-inline-notification class="recorded" state="error" heading="Stopped" heading-tag="h3"
    dismiss-button="false">${said}${held ? nothing : noteAction(another ? action : RERUN, clear)}${asked === nothing
      ? stopEvidence(d) : nothing}</p-inline-notification>`;
  // a gate's stop is one framed group named for it: its question stays its own panel, outside the alert, between
  // what to do and the stop's evidence, which closes the group
  return asked === nothing ? alert : html`<div class="stop-group" role="group" aria-label="Stopped">${alert}${
    asked}${stopEvidence(d, "Details of the stop")}</div>`;
}

// The shown stop's evidence, folded closed, last in its stop: a usage gate's too, never in its question.
function stopEvidence(d, summary = "Details") {
  const r = d.reading ?? {};
  return r.record && r.evidence ? html`<div class="stop-evidence">${toggle(`${d.key}:stop-evidence`, summary,
    text(r.evidence, { cls: "recorded" }))}</div>` : nothing;
}
