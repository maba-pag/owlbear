import { html, nothing } from "/assets/lit-html/3.3.3/lit-html.js";
import { statusLine } from "/assets/page/config/unset.mjs";
import { DIALOG, state, show, several, formsOf, send, starts } from "./state.mjs";
import { toggle, button, hd, text, info, notice, refusal } from "./widgets.mjs";
import {
  questionForm, retryForm, criteriaPanel, checkForm, mergeForm, restartButton, pullbackNote, stopNotice,
} from "./forms.mjs";
import { decisionForm, visualSection, beforeSection, roundRefused } from "./visual.mjs";
import { spendLines, planInfo, roundsInfo, stepper } from "./progress.mjs";
import { activityLog, split } from "./activity.mjs";
import { approval, briefInfo } from "./brief.mjs";
import { watcherSection } from "./watcher.mjs";
import { improvementSection } from "./improvement.mjs";
import { detailsOn, detailsSwitch } from "./details.mjs";
import { actionItems } from "./actions.mjs";
import { toolUse } from "./tooluse.mjs";

function detailHead(d) {
  let intent = nothing, amend = nothing;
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
  const under = [d.brief.title && d.slug, several() && `in ${d.projectName}`].filter(Boolean).join(" \u00b7 ");
  return html`<div class="detail-head"><div>${hd(2, d.brief.title || d.slug, "xl", { tabindex: "-1" })}${under
    ? text(under, { size: "sm", color: "contrast-medium" }) : nothing}</div><div class="row">${
    detailsSwitch()}${amend}${intent}
    </div></div>`;
}

// The tag says the status; the line keeps its stage only where the stage says more than the tag.
function said(line, label) {
  const [stage, rest] = split(line);
  return stage && stage !== label ? line : rest;
}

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
  return html`<p class="next">${d.release_look.text} ${d.release_look.ready
    ? button("Mark done", done, off) : nothing}</p>${kept === undefined ? nothing : refusal(kept)}`;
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
  return html`${detailHead(d)}
    <div class="row status"><p-tag variant=${variant} compact="true">${label}</p-tag>${
      text(said(statusLine(d), label))}</div>
    ${releaseLook(d)}
    ${d.now && label !== "Done" ? text(d.now, { size: "sm", color: "contrast-medium" }) : nothing}
    ${refusedTop}
    ${d.settings_fault ? notice("error", "Settings could not be read", d.settings_fault,
      "Delivery assumes nothing from them; Pause and the other controls still work.") : nothing}
    ${label === "Stopped" || d.stop_evidence || d.recovery ? stopNotice(d) : nothing}
    ${behind ? pullbackNote(d.pullback, d) : nothing}
    ${question}
    ${d.merge ? mergeForm(d.merge, d) : nothing}
    ${d.checks.filter((c) => c.waiting).map((c) => checkForm(c, d))}
    ${actionItems(d)}
    ${approvingNow ? approval(d) : nothing}
    ${d.diagnostics?.length ? html`<ul class="diagnostics">${d.diagnostics.map((e) => html`
      <li>Recorded ${new Date(e.at).toLocaleString()}: ${e.reason}</li>`)}</ul>` : nothing}
    ${pictures && !deciding && !waiving ? info("Before and after", pictures.lines, unjudged,
      toggle("screenshots", `Screenshots (${pictures.count})`, pictures.shots))
      : unjudged !== nothing ? info("Before and after", unjudged) : nothing}
    ${d.owner_criteria.length ? criteriaPanel(d) : nothing}
    ${d.progress ? info("Progress", stepper(d.progress), d.restartable ? restartButton(d) : nothing) : nothing}
    ${d.plan.length || d.plan_versions.versions.length ? planInfo(d) : nothing}
    ${on && d.rounds ? roundsInfo(d.rounds) : nothing}
    ${!approvingNow && (d.brief.outcome || d.criteria.length) ? briefInfo(d) : nothing}
    ${d.pullback && !behind ? pullbackNote(d.pullback, d) : nothing}
    ${on ? watcherSection(d.watcher) : nothing}
    ${improvementSection(d)}
    ${on ? info("Recent activity", activityLog(d.activity)) : nothing}
    ${spendLines(d.spend)}
    ${on ? toolUse(d) : nothing}`;
}
