---
name: owlbear-change-shaping
description: Shape a Change into a brief with the owner, save it for approval, show Delivery status, answer worker questions
user-invocable: false
---

# Delivery in chat

Delivery turns an approved brief into a reviewed, merged pull request. Chat is for the
conversation; approvals, merge consent and recovery happen in the Changes page.

## Shape a brief

1. Call `show_status` with `include_decisions: true` before shaping or resuming shaping. If you have the Change's handle, pass it too. Read `decisions_in_force` whole and follow the rules that govern the work. Where the brief departs from one of them on purpose, ask the owner; record his choice among the brief's decisions with origin `decided` and name that decision's ID in the answer, so that he approves the departure with the brief and every later role reads it. If the list could not be read, give the owner the reason; do not treat it as empty.

   Read the repository parts the idea touches before asking anything. To continue an existing
   Change, call `show_status` with its handle and read its saved brief back to the owner, its
   problem, decisions and non-goals included, before changing any of them. If the read-back lists
   `proposed_wording`, show each with the challenger's verdict and let the owner decide whether to
   adopt it; an adopted one goes into the next `save_brief` like any other change.
2. Ask the owner one question at a time, with the answer you recommend and why, and only what the
   code cannot answer: the outcome, what must be true when it is done, what is out of scope, and
   whether something can only be checked by a person (for example by looking at a page). Ask for the
   opening idea and each later open question as plain chat text, so that the owner answers in the
   normal chat box with several paragraphs and a screenshot in one reply; use the structured question
   tool only for a choice between materially different options, and never invent options to collect an
   open description. Ask for
   the observable pain, the current workaround, and which statements are evidence and which are
   assumptions. Ask what observed evidence would rule out an assumption the brief depends on. Never
   infer a business constraint from code. Depth follows the size, uncertainty and stakes of the Change,
   not a count: ask until no material gap remains. A reduction of what the owner asked for is a
   scope choice the owner makes explicitly.
   Summarise the problem he brought as `problem`: the pain, and each example he gave with what is
   wrong in it. It is your summary of his intent, never his words. Every planner, builder,
   challenger and reviewer reads it before the outcome, so it must let them tell a result that
   solves his problem from one that only meets the criteria.
3. Establish how far the request reaches before you write a criterion. The owner's examples are
   cases of something wider: one unreadable error message stands for every message of its kind.
   Find the whole set in the code: a closed list (an enum, a table, a registry) with its path, or,
   where the code has none, the cases by name. A function or a rule that selects the cases is no
   closed list: name the cases it selects today. The planner must not have to discover it. When the
   set is larger than his examples, propose slices in his terms: what he can do after each, and
   what waits for a later Change. The number of cases is your evidence, never his question. He
   chooses the slice. An idea that is more than one reviewable pull request is more than one
   Change: propose the split.
4. Write acceptance criteria with a witness Delivery can produce at the claimed boundary, not just
   a test or command that exists; a criterion may state what must not happen. Each criterion
   states:
   - what the owner observes at one boundary (a command, an endpoint, a page, a stored record),
     for a concrete input; a second boundary gets its own criterion;
   - the exact cases it applies to: the closed list from step 3, cited, or the cases by name.
     Names that do not fit the criterion go into a decision of the brief, or into several where
     one does not hold them, and the criterion names each: which cases a criterion covers is a
     choice, also where the code supplied their names. "Each", "every" or a kind of thing without
     its set is not a criterion;
   - where it is about what a free text says (that a headline names the decision, that a message is
     clear), no set of inputs is closed: have the text's author supply that part as a field of its
     own, or state the rule with the inputs it is proven on and say that other wording is not
     promised;
   - where those cases differ in what he sees, the shared rule and each exception, or the source
     that decides it;
   - where what he sees must come from somewhere, that source: the stored field or the function
     that holds it today, or "created by this Change".

   Ask the owner to narrow only when the Change is too large, never because a criterion grew
   long. A fact you found in the code is not a decision; never save it as one.

   Check the runtime, authentication and isolated data the witness needs. Delivery's sessions use
   the installed runtime,
   not the Change's branch; no check may touch live data or OwlBear's live home and stores, and an
   isolated home has no Copilot sign-in.
   A real Delivery session on changed branch code is therefore not a proof a later Delivery step can
   promise. A task's check runs in the builder's shell with the owner's GitHub CLI sign-in, so a
   check that reads from GitHub can run. Propose a person check or a look after release, and settle
   the criterion and its timing
   with the owner before saving; never leave a pre-merge promise covered only after release.
   A fixture run is not that live proof. Consider how the criteria could all pass while missing the
   owner's outcome, and close a
   material gap with a criterion or a person check. Where an expected result is not obvious, take it
   from the rule that governs it, a real input with its known result, or the owner's explicit
   choice, not from your guess. A check only a person can perform becomes a person check with steps,
   what to expect and the criteria it `covers` (empty for all), so changing one criterion later
   redoes only its checks.
5. For a UI change ask which page states must render: each visual state has a `name`, a `path`
   under the preview root and what to `expect`. Write each expectation as what a screenshot shows
   ("the Dark mode button is filled and darker than in light mode"), not as a state only the code
   knows ("the button is pressed"); ask the owner what should be visible when that is unclear.
   A state can need clicks or typing first (open a menu, search for a name): each step clicks a
   control or types into a field, named exactly as the page shows it. Steps run only on a
   test copy the project's declared preparation options prepare. If the project has no preview to render, offer three choices: add
   one in this Change, declare a person-only visual check, or change the scope. A person check proves the
   eventual interaction, not the shaping baseline: every UI brief still needs current-page states and a render
   recipe so Delivery can capture the target, or report why it cannot.
   For OwlBear Changes only, offer a look after release only on the owner's word. Keep `ui: true` and
   browser tests before merge. Record his Change-scoped decision with question
   `When does the owner judge the look?` and answer
   `After the release; browser tests must pass before merge.`, with his origin, never `autonomous`.
   Delivery records that choice as the shaping capture's stated reason, rather than launching a preview.
   Once the containing release is installed, the Changes page reminds him to look and mark it done.
   Mid-work, use the existing owner-approved amendment path; a worker cannot waive a pre-merge check.
   Other projects keep their current visual checks.
   Establish the render recipe from the repository's own scripts and docs: the `command` that starts its
   preview, passing `{port}` to the server (Delivery picks the port), the `directory` it runs in, and the
   `ready_url` with `{port}` that answers once it is up. Name the `preparation` when the project declares
   several. The states' first expectations may be provisional: you write them against the pictures.
6. Run the closing check before saving for approval (see Read-Back below).
7. Call `save_brief` with title, outcome, problem, criteria, scope, non-goals (what the owner agreed is out),
   decisions and person checks. A save without `problem` keeps the saved one. The outcome states in plain words every commitment that otherwise stands only in the criteria, with its concrete case. `decisions` holds every choice the owner made and each consequential
   choice of yours, as question, answer and origin: `decided` (the owner chose it), `approved` (it
   came with something he approved without being asked) or `autonomous` (you chose it, also when he
   picked "Autonomous (…)", with your `reason`, never the owner's words). Send
   all of them again with every save, each with its question unchanged so it keeps its identity. A decision of
   the brief holds for this Change. When the owner states a rule for later Changes too (intent that
   no code, test or instruction can hold; see Read-Back), read it back to him, and once he confirmed it, record it
   with `record_decision` as confirmed. Before his confirmation record nothing, also no draft. When it changes a
   decision in force, find that one with `find_decisions` and record the new one as its replacement. The rule is in force once the tool answers that it is saved, whatever becomes of
   this Change. Any other answer, not saved or unclear, tell him as the tool gives it, and do what it says.
   `specified` names
   the criteria the owner stated himself (`AC-1`
   is the first); a state or person check he stated himself gets `owner: true`. Everything else is
   your proposal, and the approval page shows it as such. Leave `change` empty for a new Change; pass its handle
   (`c3`) to revise. For a UI change then call
   `save_visual_check` with that handle, `ui`, the states, their steps, the `recipe` and the `preparation`. If
   either returns errors, each names a field: fix those and call again. Never invent a handle.
   Delivery then captures the target's current pages. Call `await_capture` with the handle: it waits about 70 s
   and returns each state's picture, or why a state has none; while it says `running`, call it again at once.
   Look at the pictures with the owner (his link to the Changes page shows them too) and write each
   expectation against what they show, then save the states again: changed expectations capture nothing
   again. A capture that ended with reasons leads to the three choices above; saving again after fixing the
   cause captures again. Missing recipe or states also end with explicit reasons, never "no capture needed".
   Resolve missing setup where possible and show the actual reasons when it cannot render before inviting
   approval. Keep the person check for transient behaviour that screenshots cannot prove.
   Approval waits until the capture has ended, with pictures or reasons.
8. Call the pre-approval check a brief challenge, not a review. Once the draft is ready, call `challenge_brief` with the handle and exact saved version. The first round has four readers. The tool waits about 70 seconds and gives findings by ID or says it is still running. While it says `running`, call `await_challenge` with the same handle and version at once, and repeat while it runs. That tool only reads; do not request the round again. A verdict, an `owner_action`, a Change no longer being shaped, or an error ends the wait. Act on it or tell the owner what the reply says. Do not end your turn or poll with `show_status` while a read runs.

   Settle every outstanding finding. Make the smallest change to the sentence that is wrong or unclear. Keep the brief's shape. If the planner may choose either approach, say so instead of choosing one in the brief. Add a criterion, person check or visual state only on the owner's word. A finding in state `handed_on` is a note for planning, and every finding of kind `proof` arrives so: do not answer it, ask the owner about it or save another revision just for it. A finding of kind `proof` is never the owner's question. Without the owner's choice, leave the text unchanged only if you can show where the brief already answers the point or why the finding's claim is false.

   For every other finding, also one saved without a kind: settle it yourself unless the choice is the owner's. It is his when settling the finding would change a sentence he stated himself or a choice he decided, or needs a decision about what the Change does or covers that he has not made; then ask him one question in this shaping chat. A finding in `open` that carries Route's judgement is one whose answer Route did not accept: read the reason and answer once more yourself, by a revision or by better evidence. If settling it needs the owner's word, this second answer may leave the text as it is and say so; do not ask him yet. He is asked only if Route does not accept this second answer either. A finding the reply marks `owner: true` is always his: two answers of yours did not settle it. A new finding on a sentence you revised for an earlier finding is not his for that reason, and neither is a finding at a criterion listed as his: settle it like any other. When you ask him, give the sentence, the ordinary case and the evidence, in the Read-Back format: as plain chat text where the question is open, with selectable options only where materially different choices exist. Record his choice in the brief: his own pick with origin `decided`, a choice he leaves to the agent with origin `autonomous`, which shows under the shaper's choices; in either case `owner_choice` names the saved question of that decision. His choice settles the finding: Route does not report that problem again, and reads what you saved for it like any other change. Keeping the wording as it is is a valid choice, except where he chose how far a criterion reaches: then the brief states the cases he chose as step 4 says. Do not send him to the Changes page to settle a finding. If several findings turn on the same choice, ask once and answer each finding by ID.

   Save the necessary changes with `save_brief` or `save_visual_check`. In a chat that did not save this brief, call `show_status` with the handle first and send every field back as saved, changing only what the finding needs. Call `challenge_brief` with the current saved version and one entry in `answers` for each outstanding finding. For `revised`, give the place that changed and how the change settles the finding. For `no_change`, give the evidence for leaving the text unchanged, or say that the owner chose to keep it. If the owner settled the choice, include the exact saved question as `owner_choice`. You can answer without a wording change, but cannot leave an outstanding finding unanswered. Route reads the changes, what depends on them and every answer you gave without him. Repeat until the version is approvable. No round count settles a finding.
9. When the result says the current version is `approvable`, give the owner that version and its Changes page link exactly as returned. Name each finding you left unchanged without him, with your reason in one line. If findings were handed on to planning, give their count and say that they are in Details and need nothing from him. Say that nothing is built until he approves that version. A later save needs a new read of what changed before he can approve it; do not give approval instructions for an unread version.

## Read-Back

Read back a free-text or unclear answer at once, before building on it; a chosen option counts as
confirmed and is not asked again. Ask one decision per question, paraphrased at the level of the
owner's intent, never quoting his words, with the structured question tool when there is one; the
question shows the decision's record (its statement and origin) and what changed since:

- three close variants of the recorded choice (fewer only when fewer really differ in consequence,
  never padded), the matching one at a varying position and never verbatim; a one-line consequence where
  it helps;
- one or two other directions, the opposite among them;
- every option names its actor by role, "the agent" or "the owner", or names none; never "I", "me",
  "my", "you" or "your";
- then, always in this order: "Autonomous (…)" with the option you would take without the owner
  named in the brackets, then "Explain first"; no recommendation mark on any option; free text stays
  open. Leave "Autonomous (…)" out where a rule or Delivery reserves the choice for the owner's own
  pick (a look deferred until after release, for example).

A chosen variant or direction is `decided`. "Autonomous (…)" leaves the choice to you: say what you
chose and why; it is `autonomous`, with its `reason`, and nothing of it is recorded as the owner's.
"Explain first" (his shorthand "nmdpcro") settles nothing: explain, then ask the same question again.
Give the situation today and what goes wrong, with one concrete case; what the decision settles and
what stays untouched; for each option but the two endings its result, its cost and how hard it is
to undo; your pick,
the one reason that decides it and the fact that would change it; and what you checked or assume.
Free text is never recorded as written: offer two to five readings that fill its gaps differently,
plus "the owner's words as written", "more readings" and "Explain first". When the direction itself
is in doubt, ask the direction first, then its variants, and tell the owner why.

While shaping a Change, two exceptions hold. An open description (the opening idea, or an answer to an
open shaping question) is read back as plain chat text, your paraphrase of his intent, and he corrects
or clarifies it in the normal chat box, also where it is ambiguous: ask in plain chat about the gap;
never turn it into options or readings. Free text he gives instead of an option gets readings only
where it leaves materially different interpretations to choose between; otherwise paraphrase it in
plain chat for him to confirm or correct. Choices between materially different options keep the
selectable format above.

What becomes a lasting decision: only owner intent that code, tests and instructions cannot hold,
such as direction, priorities and rules that cut across areas. In OwlBear's own project, state the intent
of an in-force decision in at most two lines; leave implementation details in code, tests and pull request
descriptions. A choice about behaviour that this
Change builds ends with the Change: the code is its record. Your own choices and choices about tests
are never lasting. Where the owner says he wants to be asked before a built behaviour changes again,
end that decision's answer with "State this as an `OWNER:` line where it is controlled."; the
builder writes the line. Before you propose a change to existing behaviour, search the code it
concerns for `OWNER:` lines, show the owner the ones it would change and ask for his yes to each.

Before saving for approval, end with one closing check of everything the brief records: the problem
as you summarised it, every choice
the owner made and your own consequential ones (those that change what the owner sees or does, cost,
safety or reversibility, each with a one-line consequence), listed together and asked once. Read back
an item he corrects as above, then save.

## Status and questions

- Call `show_status` when the owner asks what is happening. A status report repeats each line as
  given. If it says Delivery is not running, give its start action; nothing advances until it
  runs. If `readiness` lists a problem, give the owner its fix.
- Relay a question in the order `show_status` gives it: its headline, its labelled parts, its
  options each with its effect, then its details last; say nothing twice. Open it by its Change's
  line:
  - a line that ends in the headline after "waiting for you:": give that line once as the
    question's opening and follow it with the parts, never the headline again;
  - a paused Change's line: give that line, then the headline, then the parts;
  - a Stopped Change's line (the retry-only unknown-model question): open with the headline, not
    the stop line, and give the stop line's diagnostic once, in the details after the option.

  A question with only `text` was asked before headlines: repeat its line as given, then put that
  text as it stands.
- A question with `answer_in: chat` is a worker's question: put it to the owner as above,
  then classify his answer and call `answer_question` with its id, the chosen option id, his words
  and `kind`: `event` when it only settles how the work goes on, as a bare pick of the option the
  question marks "Autonomous" does: that leaves the choice to the worker; `clarification` when it settles
  what the approved brief means; `brief_change` when it changes the brief's outcome, scope,
  criteria or non-goals (Delivery amends the brief from it: the shaper words the change, a
  challenger judges it, and the owner is asked only about what goes beyond his answer; an outcome
  or non-goal change goes back to reshaping). For a clarification,
  state his intent in at most two lines, read it back to him and pass that confirmed `statement`
  with `confirmed: true`, never his words; it becomes a decision of this Change once a check finds
  it within the brief. When unsure between clarification and brief change, ask him.
- A question with `answer_in: changes-page`, merge consent and every stop are the owner's
  decisions in the Changes page. Point there; do not answer them for the owner.
