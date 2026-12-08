import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";
import { DIALOG, state, show, several, formsOf, send, starts } from "./state.mjs";
import { toggle, button, hd, text, info, notice, refusal } from "./widgets.mjs";
import {
  questionForm, retryForm, criteriaPanel, checkForm, mergeForm, restartButton, pullbackNote, stopNotice, asking, LIFTS,
  abandoning,
} from "./forms.mjs";
import { decisionForm, visualSection, beforeSection, roundRefused } from "./visual.mjs";
import { spendLines, planInfo, roundsInfo, stepper } from "./progress.mjs";
import { activityLog, split } from "./activity.mjs";
import { approval, briefInfo } from "./brief.mjs";
import { watcherParts, watcherSection } from "./watcher.mjs";
import { improvementSection } from "./improvement.mjs";
import { detailsOn, detailsSwitch } from "./details.mjs";
import { actionItems } from "./actions.mjs";
import { toolUse } from "./tooluse.mjs";

function detailHead(d) {
  let intent = nothing, amend = nothing, end = nothing;
  if (!d.finished && d.step !== "cleanup") {
    const abandon = async () => {
      const told = abandoning(d);
      if (!(await ask({ ...told, now: `${told.now} A running step finishes first; the Change is abandoned after it.`,
        instead: "The Change stays as it is." }))) return;
      if (await send("/intent", { intent: "abandon" }, d) && state.selected === d.key) {
        state.started = { text: "Abandon requested: the running step finishes first, then the Change is abandoned." };
        show();
      }
    };
    end = button("Abandon", abandon, { variant: "secondary", icon: "delete", aria: DIALOG, id: "abandon" });
  }
  if (!d.finished) {
    const body = { intent: d.paused ? "resume" : "pause" }, said = d.paused
      ? "Resumed: Delivery goes on once no question, check or stop holds the Change."
      : "Pause requested: the running step finishes first, then nothing new starts until you resume.";
    const go = async () => {
      if (await send("/intent", body, d) && state.selected === d.key) {
        state.started = { text: said };
        show();
      }
    };
    intent = button(d.paused ? "Resume" : "Pause", go, d.paused ? { icon: "play", id: "intent", ...starts(d) }
      : { variant: "secondary", icon: "pause", id: "intent" });
    if (d.brief.approved === d.brief.version && d.amendments?.request != null) {
      const request = async () => {
        const words = await ask({
          title: "Request a brief change?", yes: "Request amendment", no: "Keep the brief",
          reason: "What do you want to change?", limit: 500,
          now: "The running step finishes first. Its work is kept; the next step waits for this amendment.",
          then: "The shaper prepares exact wording and an independent challenger checks it, using AI credits. "
            + "What your request settles may apply by itself; anything beyond it or unclear comes back to you.",
          after: "Earlier brief versions stay unchanged. A change to the outcome or non-goals needs reshaping. "
            + "After an amendment applies, you can object on the Brief panel. Existing pauses stay in force.",
          instead: "The approved brief and the Change stay as they are.",
        });
        if (!words || !(await send("/intent", { intent: "change", text: words }, d))
          || state.selected !== d.key) return;
        state.started = { text: "Brief change requested: Delivery prepares an amendment after the current step. "
          + "Existing pauses are kept." };
        show();
      };
      const why = [d.amendments.request, starts(d).title].filter(Boolean).join(". ");
      amend = button("Request a brief change", request, { variant: "secondary", aria: DIALOG,
        disabled: Boolean(why), title: why || undefined });
    }
  }
  // The handle the large first line, the title under it the main text; the project, where several show, beside it.
  return html`<div class="detail-head"><div>${hd(2, named(d), "xl", { tabindex: "-1" })}${d.brief.title
    ? text(d.brief.title, { size: "sm", weight: "bold" }) : nothing}${several()
    ? text(`in ${d.projectName}`, { size: "sm", color: "contrast-medium" }) : nothing}</div><div class="row">${
    detailsSwitch()}${amend}${end}${intent}
    </div></div>`;
}

// A Change is named by its handle; a row without one, such as an unloadable Change's whose record names none, by its
// slug, labelled as one.
export function named(c) {
  return c.handle || c.reading?.handle || `slug: ${c.slug}`;
}

// What a tag says in a status line's own words: a segment saying only that reads once, as the tag.
const TAGGED = { Stopped: "stopped", "Your turn": "waiting for you" };

// *line* (what happened) less the segments that only restate the tag *label*; an age or reason beside them stays.
export function untagged(line, label) {
  const same = TAGGED[label];
  return same ? line.split(" \u00b7 ").filter((s) => s !== same).join(" \u00b7 ") : line;
}

// The tag says the status; the line keeps its stage only where the stage says more than the tag.
function said(line, label) {
  const [stage, rest] = split(line), told = untagged(rest, label);
  return stage && stage !== label ? [stage, told].filter(Boolean).join(" \u00b7 ") : told;
}

// The now line under the status line *head*, less the stage that line already names; nothing when that is all.
function nowBeyond(now, head) {
  const [first, rest] = split(now), [stage, after] = first ? [first, rest] : [rest, ""];
  return stage === (split(head)[0] || head) ? after : now;
}

// The status line after what happened, with no stop shown: what the owner must do, then why, unless a form below
// says why (his open question in its own words, a pull-back its reason).
function reading(d, r) {
  const q = d.question, todo = r.do ?? [];
  const told = (q && (r.why === q.headline || r.why === q.text)) || d.pullback?.state === "behind";
  const paused = r.resume ? ` ${LIFTS}.` : "";
  return html`${todo.length ? text(`What to do: ${todo.join(", then ")}.${paused}`, { weight: "semibold", cls: "todo" })
    : nothing}${r.why && !told ? text(r.why, { cls: "recorded why" }) : nothing}`;
}

function diagnosed(list) {
  return list?.length ? html`<ul class="diagnostics">${list.map((e) => html`
    <li>Recorded ${new Date(e.at).toLocaleString()}: ${e.reason}</li>`)}</ul>` : nothing;
}

// The evidence beside a shown stop that holds its own apart, after that stop's fold in the notice: one closed fold per
// source, each fact once. A diagnostic that is the stop's evidence shows in the stop's fold only.
function folds(d, r, watched) {
  const kept = (d.diagnostics ?? []).filter((e) => !r.evidence || e.reason !== r.evidence);
  return html`${kept.length ? toggle(`${d.key}:diagnostics`, `Diagnostics (${kept.length})`, diagnosed(kept))
    : nothing}${watched ? toggle(`${d.key}:watcher`, "Watcher", watcherParts(d.watcher)) : nothing}`;
}

// The card's now line, less the failure being waited out (reading.failing): what happened names it already.
export function nowLine(c) {
  const failing = c.reading?.failing;
  return failing && c.now ? c.now.replace(` \u00b7 ${failing}`, "") : c.now;
}

// Recent activity keeps each entry, less a recorded text that is one the page already says (*facts*: the shown stop,
// the texts its record was logged with whole, a shown diagnostic, the pull-back's reason): such an entry reads as what
// happened alone. Any other text stays whole.
function unrepeated(events, facts) {
  const said = new Set(facts.map((f) => f.trim()));
  const kept = ([k, v]) => !(TEXTS.has(k) && typeof v === "string" && said.has(v.trim()));
  return events.map((e) => Object.fromEntries(Object.entries(e).filter(kept)));
}
const TEXTS = new Set(["reason", "detail", "message", "error", "notice", "why"]);

const PAUSED = /· paused by you/;

// The pending release look of a finished Change, on its card (*card*) and in its detail. "Mark done" refused on the
// card keeps its reason by the look, in both places, until he presses "Mark done" for that Change again.
export function releaseLook(d, card = false) {
  if (!d.release_look) return nothing;
  // The one button on a card that writes: off while its project is not read, as what shows of it is as last read.
  const why = state.unread.get(d.project);
  const off = why === undefined ? {}
    : { disabled: true, title: `Shown as last read: its project was not read (${why})` };
  const kept = state.onCards.get(d.key);
  const done = () => {
    state.onCards.delete(d.key);
    return send("/release-look", {}, d, "", card);
  };
  // what pressing it does: it only acknowledges the look (release_look.router), a pull-back still due stays due
  const does = `Pressing \u201cMark done\u201d acknowledges the release look and starts no work${
    d.pullback?.state === "behind" ? "; the pull-back stays due" : ""}.`;
  return html`<p class="next" data-part="choices">${d.release_look.text} ${d.release_look.ready
    ? html`${does} ${button("Mark done", done, off)}` : nothing}</p>${kept === undefined ? nothing : refusal(kept)}`;
}

export function badge(c) {
  if (c.stopped) return ["error", "Stopped"];
  if (c.release_look?.ready || c.release_look?.error) return ["warning", "Your turn"];
  if (PAUSED.test(c.line)) return ["secondary", "Paused"];
  if (c.actor === "you") return ["warning", "Your turn"];
  if (c.line.startsWith("Done")) return ["success", "Done"];
  if (c.line.startsWith("Abandoned")) return ["secondary", "Abandoned"];
  return c.actor === "github" ? ["secondary", "GitHub"] : ["info", "Delivery"];
}

// What the owner needs to act always shows; the record behind it shows with the details (detailsOn).
export function detailView(d) {
  const [variant, label] = badge(d), forms = formsOf(d), on = detailsOn();
  const was = state.refused;
  if (was && was.forms !== forms) {  // #914: a refusal whose form went stays on top of its Change until he acts or goes
    state.refused = was.key !== d.key ? null : was.kept ? was
      : was.form && !was.unsure ? { ...was, form: "", kept: true } : null;
  }
  const refusedTop = state.refused && !state.refused.form ? refusal(state.refused.text, state.refused.unsure)
    : nothing;
  const behind = d.pullback?.state === "behind";
  const r = d.visual_round, deciding = r && r.outcome === "ask" && d.question?.options.some((o) => o.id === "fail");
  const amending = (d.amendments?.list ?? []).find((a) => a.state === "proposed");
  const pictures = d.visual ? visualSection(d.key, d.visual, d.before, d.visual_existing_errors, deciding, d.reference,
    amending, d.question)
    : d.before ? beforeSection(d.key, d.before, d.reference) : null;
  // A judge's model is unknown: the shaped question to use the round anyway shows its pictures before its options.
  const waiving = Boolean(pictures && r?.outcome === "model" && d.question?.headline
    && d.question.cause?.endsWith(":visual-model"));
  const unjudged = roundRefused(r, d.visual);
  const approvingNow = d.step === "shape" && d.brief.approved !== d.brief.version;
  let question = nothing;
  if (d.question) {
    question = deciding ? decisionForm(d.question, r, html`${pictures.lines}${pictures.shots}`, d)
      : d.retry ? retryForm(d.question, d.retry, d)
      : questionForm(d.question, d, waiving ? html`${pictures.lines}${pictures.shots}` : nothing);
  }
  const told = d.reading ?? { happened: d.line }, stop = Boolean(told.record || d.recovery);
  // the shown record decides: one holding its evidence apart folds each source; one with a single reason, as before
  const apart = stop && Boolean(told.apart), now = nowLine(d);
  // beside such a stop, the watcher's counts show in their fold only: with the details, also where none were observed
  const watched = apart && d.watcher && (on || d.watcher.outside || d.watcher.unresolved || d.watcher.reports.length);
  // a usage gate's question panel, unchanged, follows its stop notice and comes before the gate's evidence
  const grouped = stop && asking(d) && question !== nothing;
  const facts = [...(stop ? [told.why, told.evidence, ...(told.logged ?? []), ...(d.diagnostics ?? [])
    .map((e) => e.reason)] : []), d.pullback?.reason].filter(Boolean);
  const activity = facts.length ? unrepeated(d.activity, facts) : d.activity;
  const head = said(told.happened, label), moving = now && label !== "Done" ? nowBeyond(now, head) : "";
  return html`${detailHead(d)}
    <div class="row status"><p-tag variant=${variant} compact="true">${label}</p-tag><div class="reading">${
      head ? text(head) : nothing}${stop ? nothing : reading(d, told)}</div></div>
    ${behind ? nothing : releaseLook(d)}
    ${moving ? text(moving, { size: "sm", color: "contrast-medium" }) : nothing}
    ${refusedTop}
    ${d.settings_fault ? notice("error", "Settings could not be read", d.settings_fault,
      "Delivery assumes nothing from them; Pause and the other controls still work.") : nothing}
    ${stop ? stopNotice(d, grouped ? question : nothing) : nothing}
    ${behind ? html`${pullbackNote(d.pullback, d)}${releaseLook(d)}` : nothing}
    ${grouped ? nothing : question}
    ${d.merge ? mergeForm(d.merge, d) : nothing}
    ${d.checks.filter((c) => c.waiting).map((c) => checkForm(c, d))}
    ${actionItems(d)}
    ${approvingNow ? approval(d) : nothing}
    ${apart ? folds(d, told, watched) : diagnosed(d.diagnostics)}
    ${pictures && !deciding && !waiving ? info("Before and after", pictures.lines, unjudged,
      toggle("screenshots", `Screenshots (${pictures.count})`, pictures.shots))
      : unjudged !== nothing ? info("Before and after", unjudged) : nothing}
    ${d.owner_criteria.length ? criteriaPanel(d) : nothing}
    ${d.progress ? info("Progress", stepper(d.progress), d.restartable ? restartButton(d) : nothing) : nothing}
    ${d.plan.length || d.plan_versions.versions.length ? planInfo(d) : nothing}
    ${on && d.rounds ? roundsInfo(d.rounds) : nothing}
    ${!approvingNow && (d.brief.outcome || d.criteria.length) ? briefInfo(d) : nothing}
    ${d.pullback && !behind ? pullbackNote(d.pullback, d) : nothing}
    ${on && !apart ? watcherSection(d.watcher) : nothing}
    ${improvementSection(d)}
    ${on ? info("Recent activity", activityLog(activity)) : nothing}
    ${spendLines(d.spend)}
    ${on ? toolUse(d) : nothing}`;
}
