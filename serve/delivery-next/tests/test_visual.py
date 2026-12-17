import asyncio
import base64
import dataclasses
import functools
import http.server
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from playwright import sync_api
from pydantic import ValidationError

from owlbear_delivery_next.change_contracts import tools
from owlbear_delivery_next.change_contracts.inbox import AnswerItem
from owlbear_delivery_next.change_contracts.models import (
    VISUAL,
    Brief,
    Change,
    Criterion,
    Environment,
    ErrorKind,
    Exit,
    Names,
    PersonCheck,
    Plan,
    Step,
    StepKind,
    Stop,
    Task,
    VisualState,
)
from owlbear_delivery_next.change_contracts.permissions import Policy
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.change_contracts.visual_records import (
    DetectorFinding,
    DetectorScan,
    JudgeConflict,
    JudgeFinding,
    JudgeVerdict,
    OwnerCriterion,
    PageError,
    VisualResult,
    VisualRound,
)
from owlbear_delivery_next.change_flow import brief_tools, loop
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.commands import cli, runner
from owlbear_delivery_next.impeccable import design_tools, detector, pack_files
from owlbear_delivery_next.local_system import processes
from owlbear_delivery_next.project_host import api, host
from owlbear_delivery_next.runtimes import sdk_adapter, step_input
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.settings import carried, config
from owlbear_delivery_next.state_store import briefs
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import before, check, decision, held, judges, merge, sessions, visual

from .test_question_shape import shaped

NOW = datetime(2026, 10, 10, 12, tzinfo=UTC)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
MISSING = "Executable doesn't exist"
HOME = VisualState(name="home", path="/", expect="The greeting is centred")
HEAD = "a" * 40  # judged, route, repair and loop.apply take the head as given; none reads a checkout


def git(cwd, *args):
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)  # noqa: S603, S607
    return done.stdout.strip()


@pytest.fixture
def clone(tmp_path, change_repo):
    return with_origin(change_repo, tmp_path)


def with_origin(work, tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    return work


def commit(work, name, text="x\n"):
    (work / name).parent.mkdir(parents=True, exist_ok=True)
    (work / name).write_text(text)
    git(work, "add", name)
    git(work, "commit", "-q", "-m", f"edit {name}")
    return git(work, "rev-parse", "HEAD")


def change(worktree="", states=(HOME,), slug="c1", **fields):
    plan = Plan(tasks=[Task(id="t1", title="one", scope=["web"], checks=["npm test"])])
    names = Names(branch=f"owlbear/{slug}", target="main", worktree=str(worktree))
    brief = Brief(version=1, ui=bool(states), visual=list(states))
    return Change(slug=slug, brief=brief, plan=plan, step=Step(kind=StepKind.MERGE), names=names, **fields)


def rv(verdict, findings=()):
    return tools.ReviewResult(verdict=verdict, findings=list(findings), covered_paths=["home-1280.png"])


def draft(**fields):
    base = {"title": "Greet", "outcome": "The page greets the owner.", "criteria": ["The page greets Ada"]}
    return brief_tools.BriefDraft(**(base | {"scope": ["web"]} | fields))


# Brief


def test_a_ui_brief_needs_states_or_a_person_check_and_states_stay_under_the_preview_root():
    check_brief = brief_tools.check_brief
    assert any("empty for a UI Change" in e for e in check_brief(draft(ui=True)))
    person = {"name": "look", "steps": ["Open the page"], "expect": "Hallo"}
    assert any("visual: true" in e for e in check_brief(draft(ui=True, person_checks=[person])))
    assert check_brief(draft(ui=True, person_checks=[person | {"visual": True}])) == []
    home = [HOME.model_dump(exclude={"version", "steps"})]
    assert check_brief(draft(ui=True, visual=home))[0].startswith("recipe: empty for a UI brief with states")
    recipe = {"command": "npm run dev -- --port {port}", "directory": ".", "ready_url": "http://127.0.0.1:{port}/"}
    assert check_brief(draft(ui=True, visual=home, recipe=recipe)) == []
    fixed = recipe | {"command": "npm run dev -- --port 5173"}  # TD-40: the capture would wait on another port
    assert check_brief(draft(ui=True, visual=home, recipe=fixed))[0].startswith("recipe.command: no `{port}`")
    bad = [{"name": "a", "path": "/../x", "expect": "e"}, {"name": "a", "path": "//evil", "expect": "e"}]
    errors = check_brief(draft(visual=bad))
    assert sum("must stay under the preview root" in e for e in errors) == 2
    assert "visual: names repeat - give each state its own name" in errors
    reserved = check_brief(draft(person_checks=[person | {"name": VISUAL}]))
    assert any("reserved for the visual check" in e for e in reserved)
    with pytest.raises(ValidationError):
        draft(visual=[{"name": f"s{i}", "path": "/", "expect": "e"} for i in range(7)])
    with pytest.raises(ValidationError):
        draft(visual=[{"name": "s", "path": "/", "expect": "e" * 301}])


def test_revising_a_state_raises_only_its_version():
    home, about = {"name": "home", "path": "/", "expect": "Hallo"}, {"name": "about", "path": "/about", "expect": "Us"}
    first = briefs.drafted(None, draft(ui=True, visual=[home, about]), "c1", "c1", Profile())
    second = briefs.drafted(
        first, draft(ui=True, visual=[home | {"expect": "Hallo, Ada"}, about]), "c1", "c1", Profile()
    )
    assert [(s.name, s.version) for s in second.brief.visual] == [("home", 2), ("about", 1)]


def test_marking_a_person_check_visual_is_a_new_procedure():
    look = {"name": "look", "steps": ["Open the page"], "expect": "Hallo"}
    first = briefs.drafted(None, draft(person_checks=[look]), "c1", "c1", Profile())
    second = briefs.drafted(first, draft(person_checks=[look | {"visual": True}]), "c1", "c1", Profile())
    assert [(p.visual, p.procedure) for p in second.checks] == [(True, 2)]


# UI detection by diff


def test_a_ui_diff_without_a_visual_check_asks_once_and_not_ui_is_a_decided_decision(clone):
    head = commit(clone, "web/app.css")
    c = change(clone, states=())
    ui = visual.ui_paths(c, head)
    assert ui == ["web/app.css"]
    assert not merge.visual_ok(c, head, ui)
    result = visual.held(c, head, ui)
    assert result.exit == Exit.ASK
    assert result.question.subject == "product"
    assert result.question.text.endswith("Does this Change alter what a person sees?\n\nDetails: web/app.css")
    shaped(result.question, "web/app.css", "Delivery cannot tell from the files whether a person sees a difference")
    assert [o.id for o in result.question.options] == ["brief", visual.NOT_UI, "pause"]
    c = loop.apply(c, result, NOW)
    reshaped, _ = loop.schedule(
        c.model_copy(deep=True), [AnswerItem(at=NOW, question=c.outcome.question, option="brief")], NOW
    )
    assert reshaped.step.kind == StepKind.SHAPE
    assert not visual.not_ui(reshaped, ui)
    c, _ = loop.schedule(c, [AnswerItem(at=NOW, question=c.outcome.question, option=visual.NOT_UI)], NOW)
    c = visual.decide(visual.decide(c, ui, NOW), ui, NOW)
    text = f"Not a UI change (brief v1, UI paths {visual.digest(ui)})"
    assert [(d.text, d.origin, d.paths) for d in c.decisions] == [(text, "decided", ui)]
    assert merge.visual_ok(c, head, ui)
    assert merge.visual_ok(c, head, [])  # fewer UI paths stay covered
    more = [*ui, "web/new.tsx"]
    assert not merge.visual_ok(c, head, more)  # a new UI path asks again
    assert visual.held(c, head, more).exit == Exit.ASK
    c.brief.version = 2  # the decision holds for its brief version only
    assert not merge.visual_ok(c, head, ui)


def test_renames_ui_directories_and_template_suffixes_count_as_ui(clone):
    commit(clone, "web/a.css")
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/main")  # the stylesheet exists on the target
    git(clone, "mv", "web/a.css", "notes.txt")
    git(clone, "commit", "-q", "-m", "move")
    commit(clone, "src/components/Button.ts")
    head = commit(clone, "site/page.njk")
    c = change(clone, states=())
    assert visual.ui_paths(c, head) == ["site/page.njk", "src/components/Button.ts", "web/a.css"]
    assert not visual.is_ui("src/a.py")


def test_a_non_ui_diff_and_a_person_check_pass_without_states(clone):
    head = commit(clone, "src/a.py")
    c = change(clone, states=())
    assert visual.ui_paths(c, head) == []
    assert merge.visual_ok(c, head, [])
    c.brief.ui = True
    assert not merge.visual_ok(c, head, [])
    c.checks = [PersonCheck(id="look", criteria=["AC-1"])]
    assert not merge.visual_ok(c, head, [])  # a person check must be marked visual
    c.checks = [PersonCheck(id="look", criteria=["AC-1"], visual=True)]
    assert merge.visual_ok(c, head, [])


def test_an_unreadable_diff_counts_as_ui(tmp_path):
    assert visual.ui_paths(change(tmp_path, states=()), "b" * 40) == ["(the diff could not be read)"]


# Gate


def test_a_passed_visual_check_holds_only_for_its_exact_head_tree_and_state_versions(clone):
    head = commit(clone, "web/app.css")
    c = change(clone)
    assert not merge.visual_ok(c, head, [])  # fail-closed without a result
    shots = [visual.Shot("home", 1280, "home-1280.png"), visual.Shot("home", 390, "home-390.png")]
    tree = visual.tree(clone, head)
    c, result = visual.judged(c, head, tree, shots, verdict=rv("pass"), now=NOW, kept=rounded(c, head, tree))
    assert (result.exit, c.visual.passed, c.visual.states) == (Exit.DONE, True, {"home": 1})
    assert merge.visual_ok(c, head, [])
    newer = commit(clone, "web/app.css", "y\n")
    assert not merge.visual_ok(c, newer, [])
    held = visual.held(c, newer, [])
    assert (held.exit, held.back_to) == (Exit.BACK, StepKind.FOLLOW)
    c.brief.visual[0].version = 2
    assert not merge.visual_ok(c, head, [])
    c.brief.visual[0].version = 1
    c.brief.criteria = [Criterion(id="AC-1", text="The page greets Ada", version=2)]
    assert not merge.visual_ok(c, head, [])  # a revised criterion voids the judgement
    assert not merge.visual_ok(c, "c" * 40, [])  # an unreadable head tree is never accepted


def err(text, width=1280, kind="console", state="home"):
    return PageError(state=state, version=1, width=width, kind=kind, text=text)


def rounded(c, head, tree="t", *, correct="pass", design="pass", setting="ask", found=()):  # noqa: PLR0913
    """The round both judges recorded, each with a verified verdict."""
    verdicts = [
        JudgeVerdict(lens="correctness", verdict=correct, usage_verified=True),
        JudgeVerdict(lens="design", verdict=design, findings=list(found), usage_verified=True),
    ]
    states = {s.name: s.version for s in c.brief.visual}
    number = len(c.visual_rounds) + 1
    kept = VisualRound(
        number=number, head=head, tree=tree, states=states, design_failures=setting, verdicts=verdicts, at=NOW
    )
    c.visual_rounds.append(kept)
    return kept


def test_an_error_is_existing_if_the_before_capture_recorded_it_for_that_state_version_and_width():
    seen = [err("TypeError: x is undefined", kind="page"), err("404 /a.png", 1920)]
    # the before shot failed after it heard the errors
    before = VisualResult(head="b", tree="t", files=[], errors=seen, at=NOW)
    after = [err("TypeError: x is undefined", kind="page"), err("404 /a.png"), err("404 /b.png")]
    new, old = visual.classify(after, before)
    assert old == [after[0]]  # same state, version, width, kind and text
    assert new == after[1:]  # seen only at another width; never seen
    assert visual.classify(after, None) == (after, [])  # no before: never a clean baseline


def test_new_errors_fail_with_the_reviewers_findings_and_existing_ones_never_fail():
    head = HEAD
    shots = [visual.Shot("home", 1280, "home-1280.png", errors=(err("old"),))]
    before = VisualResult(head="b", tree="t", files=["home-1280.png"], errors=[err("old")], at=NOW)
    c = change(before=before)
    c, result = visual.judged(c, head, "t", shots, verdict=rv("pass"), now=NOW, kept=rounded(c, head))
    assert (result.exit, c.visual.passed, c.visual.errors) == (Exit.DONE, True, [err("old")])
    verdict = rv("fix", [tools.Finding(place="home-1280.png", problem="text overflows", fix="wrap it")])
    c, result = visual.judged(c, head, "t", shots, verdict=verdict, now=NOW, kept=rounded(c, head, correct="fail"))
    assert (result.exit, result.back_to, c.visual.passed) == (Exit.BACK, StepKind.BUILD, False)
    assert c.visual.findings == ["home-1280.png: text overflows - fix: wrap it"]
    after = loop.apply(c, result, NOW)
    assert (after.step.kind, after.step.task) == (StepKind.BUILD, result.fix_task.id)
    assert any(t.id == result.fix_task.id for t in after.plan.tasks)
    shots = [visual.Shot("home", 1280, "home-1280.png", errors=(err("old"), err("boom", kind="page")))]
    c, result = visual.judged(change(before=before), head, "t", shots, verdict=verdict, now=NOW)
    assert (result.exit, c.visual.passed) == (Exit.BACK, False)
    assert c.visual.findings == [
        "home at 1280px: new page error: boom",
        "home-1280.png: text overflows - fix: wrap it",
    ]
    assert "new page error: boom" in result.fix_task.detail
    assert "text overflows" in result.fix_task.detail


def test_doubt_is_only_offered_when_nothing_is_definitely_wrong():
    head = HEAD
    good = [visual.Shot("home", 1280, "home-1280.png")]
    c = change()
    c, result = visual.judged(c, head, "t", good, verdict=unsure(), now=NOW, kept=rounded(c, head))
    assert (result.exit, c.visual.passed, result.question.options[0].next) == (Exit.ASK, False, "accept")
    assert (result.question.cause, c.visual_rounds[-1].outcome) == (decision.CAUSE, "ask")
    shaped(result.question, "round 1 at aaaaaaa did not end in a clear pass", "correctness pass; design pass")
    seen = tools.Finding(place="home-1280.png", problem="maybe wraps", fix="decide")
    c = change()
    doubtful = unsure().model_copy(update={"findings": [seen]})
    c, result = visual.judged(c, head, "t", good, verdict=doubtful, now=NOW, kept=rounded(c, head, correct="unsure"))
    assert result.exit == Exit.ASK  # an unsure judge's findings are for the owner, never an automatic repair
    noisy = [visual.Shot("home", 1280, "home-1280.png", errors=(err("boom", kind="page"),))]
    c, result = visual.judged(change(), head, "t", noisy, verdict=unsure(), now=NOW)
    assert (result.exit, c.visual.findings) == (Exit.BACK, ["home at 1280px: new page error: boom"])
    broken = [visual.Shot("home", 1280, error="/ answered 500")]
    assert visual.judged(change(), head, "t", broken, verdict=unsure(), now=NOW)[1].exit == Exit.BACK


def test_only_the_visual_review_may_be_unsure_and_it_must_say_why():
    tree = tools.Worktree("h", "b", changed=("home-1280.png",))
    bare = tools.VisualReviewResult(verdict="unsure", covered_paths=["home-1280.png"])
    assert tools.check_review(bare, tree, visual=True) == [
        "doubts: empty - an unsure verdict names each screenshot and what you cannot decide"
    ]
    assert tools.check_review(unsure(), tree, visual=True) == []
    with pytest.raises(ValidationError):
        tools.ReviewResult(verdict="unsure")


def test_a_failed_shot_keeps_the_new_errors_in_the_findings_and_long_details_split_not_cut():
    head = HEAD
    shots = [visual.Shot("home", 1280, error="/ answered 500", errors=(err("boom", kind="page"),))]
    c, _ = visual.judged(change(), head, "t", shots, verdict=None, now=NOW)
    assert c.visual.findings == ["home at 1280px: / answered 500", "home at 1280px: new page error: boom"]
    noisy = [visual.Shot("home", 1280, "home-1280.png", errors=tuple(err(f"e{i} " + "x" * 250) for i in range(30)))]
    verdict = rv("fix", [tools.Finding(place="home-1280.png", problem="text overflows", fix="wrap it")])
    c, result = visual.judged(change(), head, "t", noisy, verdict=verdict, now=NOW)
    details = [result.fix_task.detail, *(t.detail for t in result.more_fixes)]
    assert all(len(d) <= 4000 for d in details)
    assert "text overflows" in details[-1]  # the reviewer's finding survives the error noise


def test_an_unanswered_url_is_a_finding_and_a_capture_without_judgement_never_passes():
    head = HEAD
    c = change()
    shots = [visual.Shot("home", 1280, error="/ did not answer: net::ERR_CONNECTION_REFUSED")]
    c, result = visual.judged(c, head, "t", shots, verdict=rv("pass"), now=NOW)
    assert (result.exit, c.visual.passed) == (Exit.BACK, False)
    assert c.visual.findings == ["home at 1280px: / did not answer: net::ERR_CONNECTION_REFUSED"]
    for shots, verdict in (([], rv("pass")), ([visual.Shot("home", 1280, error="/ answered 500")], None)):
        c, result = visual.judged(change(), head, "t", shots, verdict=verdict, now=NOW)
        assert (result.exit, c.visual.passed) == (Exit.BACK, False)
    c, result = visual.judged(change(), head, "t", [visual.Shot("home", 1280, "f.png")], verdict=None, now=NOW)
    assert (result.exit, result.cause, c.visual.passed) == (Exit.RETRY, decision.AGAIN, False)  # judged again


# Runner flow with a fake capturer and reviewer


class FakeReview:
    def __init__(self, verdict="pass"):
        self.calls, self.verdict, self.termination = [], verdict, processes.Termination(confirmed=True)
        self.designs, self.design = [], designed  # the design judge's sessions, and how each ends

    async def __call__(self, cfg):
        if cfg.role == "design-judge":
            self.designs.append(cfg)
            return self.design(cfg)
        self.calls.append(cfg)
        payload = unsure() if self.verdict == "unsure" else rv(self.verdict)
        return Run(cfg.session_id, ending="result", payload=payload, termination=self.termination)


def designed(cfg, verdict="pass", findings=(), conflicts=()):
    """A verified two-phase design verdict over the session's images."""
    names = list(cfg.observe().changed)
    pairs = [{"pair": p, "better": "equal", "why": "same"} for p in design_tools.pairs(names)]
    look = design_tools.DesignLook(
        verdict=verdict, findings=list(findings), conflicts=list(conflicts), preferences=pairs, covered_paths=names
    )
    final = design_tools.DesignResult(**look.model_dump())
    done = processes.Termination(confirmed=True)
    return Run(cfg.session_id, ending="result", payload=final, first=look, termination=done)


def unsure():
    doubt = {"place": "home-1280.png", "question": "Is the greeting meant to wrap at 1280px?"}
    return tools.VisualReviewResult(verdict="unsure", doubts=[doubt], covered_paths=["home-1280.png"])


def checking(store, clone):
    env = Environment(check=VISUAL, command="npm run preview", directory=".", ready_url="http://127.0.0.1:4173/x")
    c = change(clone, env=env.model_copy(update={"ready_at": NOW}))
    c.step = Step(kind=StepKind.CHECK, task=VISUAL)
    store.write(Lock("c1"), c)
    return c


@pytest.fixture
def flow(tmp_path, clone, monkeypatch):
    commit(clone, "web/app.css")
    store, review = Store(tmp_path / "store"), FakeReview()
    monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: clone)
    monkeypatch.setattr(runner.sdk_adapter, "run", review)
    seen = []

    def fake(base, states, out, widths, **_k):
        seen.append(base)
        flow.widths.append(list(widths))
        out.mkdir(parents=True, exist_ok=True)
        shots = []
        for s in states:
            for w in widths:
                (out / f"{s.name}-{w}.png").write_bytes(PNG)
                shots.append(visual.Shot(s.name, w, f"{s.name}-{w}.png"))
        return shots

    monkeypatch.setattr(visual, "CAPTURE", fake)
    monkeypatch.setattr(runner.design, "pack", lambda: None)  # never this machine's Impeccable
    flow = SimpleNamespace(store=store, review=review, clone=clone, seen=seen, mp=monkeypatch, widths=[])
    return flow


def test_the_reviewer_is_told_each_new_and_existing_error_as_data(flow):
    c = checking(flow.store, flow.clone)
    c.before = VisualResult(head="b", tree="t", files=["home-1280.png"], widths=[1280], errors=[err("old")], at=NOW)
    flow.store.write(Lock("c1"), c)
    plain = visual.CAPTURE

    def noisy(base, states, out, widths, **k):
        return [
            dataclasses.replace(s, errors=(err("old"), err("boom", kind="page")))
            for s in plain(base, states, out, widths, **k)
        ]

    flow.mp.setattr(visual, "CAPTURE", noisy)
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    message = flow.review.calls[0].message
    assert "- new, home at 1280px, page error: boom" in message
    assert "- existing, home at 1280px, console error: old" in message
    client = TestClient(
        api.create_app(flow.store, "t", Host()), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    assert client.get("/api/next/changes/c1").json()["visual_existing_errors"] == ["home at 1280px, console error: old"]


def test_the_detectors_findings_are_recorded_as_evidence_and_never_fail_the_check(flow):
    def scan(*rules):
        found = [DetectorFinding(rule=r, category="quality", advisory=False, where=".card") for r in rules]
        return DetectorScan(state="home", width=1280, kind="page", scanned=True, findings=found)

    c = checking(flow.store, flow.clone)
    sources = DetectorScan(state="sources", kind="source", scanned=True, covered=["web/app.css"])  # absent there
    c.before = VisualResult(
        head="b",
        tree="t",
        states={"home": 1},
        files=["home-1280.png"],
        widths=[1280],
        design=[scan("old"), sources],
        at=NOW,
    )
    flow.store.write(Lock("c1"), c)
    plain = visual.CAPTURE

    def scanned(base, states, out, widths, **k):
        assert k["pack"] is pack
        return [dataclasses.replace(s, design=scan("old", "fresh")) for s in plain(base, states, out, widths)]

    pack = pack_files.Installed(Path("/nowhere"), "0" * 64, "")
    flow.mp.setattr(visual, "CAPTURE", scanned)
    flow.mp.setattr(runner.design, "pack", lambda: pack)
    flow.mp.setattr(
        detector,
        "scan_source",
        lambda _p, paths, _cwd: [
            detector.Finding("tiny-text", "quality", advisory=False, name="Tiny text", where=f"{p}:1", detail="")
            for p in paths
        ],
    )
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    after = flow.store.read("c1").visual
    assert after.passed  # evidence only: the reviewer's pass stands (TD-77)
    assert [(s.state, s.kind, [(f.rule, f.where, f.freshness) for f in s.findings]) for s in after.design] == [
        ("home", "page", [("old", ".card", "existing"), ("fresh", ".card", "new")]),
        ("sources", "source", [("tiny-text", "web/app.css:1", "new")]),  # the file is new on the Change
    ]


@pytest.mark.parametrize(("grant", "peak", "left"), [(None, 2, []), (1, 1, [2, 1]), (2, 2, [])])
def test_the_judges_run_in_waves_of_at_most_the_runners_grant(flow, grant, peak, left):
    flow.mp.setattr(sessions, "GRANT", grant)
    running, most, inner = [0], [0], flow.review

    async def counted(cfg):
        running[0] += 1
        most[0] = max(most[0], running[0])
        await asyncio.sleep(0.01)  # the other judges of its wave start meanwhile
        try:
            return await inner(cfg)
        finally:
            running[0] -= 1

    flow.mp.setattr(runner.sdk_adapter, "run", counted)
    c = checking(flow.store, flow.clone)
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert (most[0], len(inner.calls), len(inner.designs), after.visual.passed) == (peak, 1, 1, True)
    assert [e["left"] for e in flow.store.events("c1") if e.get("event") == "wave"] == left


def test_a_wave_left_running_stops_the_round_and_no_further_judge_starts(flow):
    flow.mp.setattr(sessions, "GRANT", 1)
    flow.review.termination = processes.Termination(confirmed=False, survivors=(4242,))
    c = checking(flow.store, flow.clone)
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert (len(flow.review.calls), flow.review.designs) == (1, [])  # the design judge never started
    assert (after.outcome.exit, after.stop.action, after.visual) == (Exit.STOP, "End processes 4242", None)


def test_both_judges_run_and_the_round_keeps_the_design_judges_blind_two_phase_verdict(flow):
    c = checking(flow.store, flow.clone)
    old = flow.store.before_dir("c1", "b" * 40)
    old.mkdir(parents=True)
    (old / "home-1280.png").write_bytes(PNG + b"before")
    c.before = VisualResult(head="b" * 40, tree="t", states={"home": 1}, files=["home-1280.png"], widths=[1280], at=NOW)
    flow.store.write(Lock("c1"), c)
    flow.mp.setattr(judges, "SHUFFLE", SimpleNamespace(random=lambda: 0.9))  # "before" comes first, as A
    seen = {"image": "home-1280-B.png", "problem": "cramped", "rule": "Layout & Space", "severity": "P1"}
    first = design_tools.DesignLook(
        verdict="fail",
        findings=[seen],
        preferences=[{"pair": "home-1280", "better": "A", "why": "B crowds the card"}],
        covered_paths=["home-1280-A.png", "home-1280-B.png"],
    )
    final = design_tools.DesignResult(**first.model_dump(), false_positives=["side-tab"])
    done = processes.Termination(confirmed=True)
    flow.review.design = lambda cfg: Run(cfg.session_id, ending="result", payload=final, first=first, termination=done)
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    [cfg] = flow.review.designs
    assert (cfg.role, cfg.first_look, cfg.submit) == ("design-judge", design_tools.FIRST, design_tools.FINAL)
    assert [(a["displayName"], base64.b64decode(a["data"])) for a in cfg.attachments] == [
        ("home-1280-A.png", PNG + b"before"),
        ("home-1280-B.png", PNG),
    ]
    assert "detector" not in cfg.message.lower().split("## judge")[0]  # held back until the first look
    assert "design detector's findings" in cfg.reveal
    [kept] = after.visual_rounds
    assert kept.blind == {"home-1280-A.png": "before", "home-1280-B.png": "after"}
    correct, design_verdict = kept.verdicts
    assert (correct.lens, correct.verdict, correct.usage_verified) == ("correctness", "pass", True)
    assert (design_verdict.verdict, design_verdict.unanchored, design_verdict.preferences) == (
        "fail",
        "fail",
        {"home-1280": "before"},
    )
    assert design_verdict.false_positives == ["side-tab"]
    assert [(f.state, f.width, f.severity, f.introduced) for f in design_verdict.findings] == [
        ("home", 1280, "P1", True)
    ]
    assert (design_verdict.model, design_verdict.effort) == ("claude-opus-5.5", "high")
    q = loop.open_question(after)  # a design fail with the default setting: the owner decides
    assert (after.visual.passed, kept.outcome, q.cause, after.step.kind) == (
        False,
        "ask",
        decision.CAUSE,
        StepKind.CHECK,
    )


OLD = PNG + b"before"  # a before picture, told apart from the after by its bytes


def paired(flow, states=None, *, on_disk=True):
    """A Change whose before capture holds home-1280.png, and no home-1920.png, at both widths."""
    c = checking(flow.store, flow.clone)
    old = flow.store.before_dir("c1", "b" * 40)
    old.mkdir(parents=True)
    if on_disk:
        (old / "home-1280.png").write_bytes(OLD)
    c.before = VisualResult(
        head="b" * 40, tree="t", states=states or {"home": 1}, files=["home-1280.png"], widths=[1280, 1920], at=NOW
    )
    flow.store.write(Lock("c1"), c)
    return c


def judged(flow, c):
    """The real round: runner._visual with only the SDK session and the capture replaced."""
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001 - the visual round's own entry


def test_the_correctness_judge_sees_a_matching_before_next_to_its_after_and_judges_the_after_alone(flow):
    c = paired(flow)
    flow.mp.setattr(judges, "SHUFFLE", SimpleNamespace(random=lambda: 0.9))
    judged(flow, c)
    [cfg] = flow.review.calls
    assert [(a["displayName"], base64.b64decode(a["data"])) for a in cfg.attachments] == [
        ("home-1280.png", PNG),
        ("home-1280-before.png", OLD),
        ("home-1920.png", PNG),
    ]
    lines = {line.split(":")[0]: line for line in cfg.message.splitlines() if line.startswith("- home-")}
    assert lines["- home-1280.png"] == (
        "- home-1280.png: state `home` at 1280px, / \u00b7 expect The greeting is centred \u00b7 home-1280-before.png "
        "is the page before the Change and home-1280.png the page after it: judge the expectation on the after "
        "picture, home-1280.png; the before shows what the Change changed"
    )
    plain_line = "- home-1920.png: state `home` at 1920px, / \u00b7 expect The greeting is centred"
    assert lines["- home-1920.png"] == plain_line
    judge = cfg.message.split("## Judge")[1]
    assert "Place: the screenshot file name" not in judge
    assert "every screenshot file name you looked at" not in judge
    assert "covered_paths: every after file name. A before file is reference only" in judge
    [design_cfg] = flow.review.designs
    blind = ["home-1280-A.png", "home-1280-B.png", "home-1920-A.png"]
    assert [a["displayName"] for a in design_cfg.attachments] == blind
    assert (
        "- home-1280-A.png and home-1280-B.png: state `home` at 1280px, a blind pair; The greeting is centred"
        in design_cfg.message.splitlines()
    )
    tree = cfg.observe()
    assert tree.changed == ("home-1280.png", "home-1920.png")
    covered = ["home-1280.png", "home-1920.png"]
    passed = tools.ReviewResult(verdict="pass", covered_paths=covered)
    assert tools.check_result(passed, tree, (), flow.clone, visual=True) == []
    on_before = {"place": "home-1280-before.png", "problem": "AC-1: off centre", "fix": "centre it"}
    placed = tools.ReviewResult(verdict="fix", findings=[on_before], covered_paths=covered)
    assert tools.check_result(placed, tree, (), flow.clone, visual=True) == [
        "place: home-1280-before.png is not a screenshot - name the screenshot file it is seen in"
    ]


def test_a_failed_shot_beside_a_matching_pair_still_goes_to_repair_before_either_judge(flow):
    c = paired(flow)
    plain = visual.CAPTURE

    def half(base, states, out, widths, **k):
        ok, _ = plain(base, states, out, widths, **k)
        return [ok, visual.Shot("home", 1920, error="/ answered 500")]

    flow.mp.setattr(visual, "CAPTURE", half)
    judged(flow, c)
    after = flow.store.read("c1")
    assert (flow.review.calls, flow.review.designs) == ([], [])
    assert (after.step.kind, after.visual.passed, after.visual.findings) == (
        StepKind.BUILD,
        False,
        ["home at 1920px: / answered 500"],
    )


@pytest.mark.parametrize(
    ("states", "on_disk", "budget"),
    [({"home": 2}, True, None), (None, False, None), (None, True, len(PNG) + len(OLD) - 1)],
    ids=["stale-state-version", "missing-on-disk", "pair-over-budget"],
)
def test_a_shot_without_a_usable_before_is_judged_from_its_after_alone(flow, states, on_disk, budget):
    c = paired(flow, states, on_disk=on_disk)
    if budget:
        flow.mp.setattr(visual, "MAX_BYTES", budget)
    judged(flow, c)
    [cfg] = flow.review.calls
    assert [a["displayName"] for a in cfg.attachments] == ["home-1280.png", "home-1920.png"]
    assert "-before.png" not in cfg.message
    assert "the page before the Change" not in cfg.message
    assert "Place: the screenshot file name. covered_paths: every screenshot file name you looked at." in cfg.message


def test_the_correctness_judges_pairs_stay_whole_within_each_sessions_limits(tmp_path, monkeypatch):
    menu = VisualState(name="menu", path="/menu", expect="The menu opens")
    about = VisualState(name="about", path="/about", expect="The team is listed")
    widths, paired_states = (1280, 1920), ("home", "about")
    out, old = tmp_path / "after", tmp_path / "before"
    out.mkdir()
    old.mkdir()
    shots = [visual.Shot(s, w, f"{s}-{w}.png") for s in ("home", "about", "menu") for w in widths]
    for s in shots:
        (out / s.file).write_bytes(PNG)
        if s.state in paired_states:
            (old / s.file).write_bytes(OLD)
    files = [s.file for s in shots if s.state in paired_states]
    c = change(states=(HOME, about, menu))
    c.before = VisualResult(
        head="b", tree="t", states={"home": 1, "about": 1}, files=files, widths=list(widths), at=NOW
    )
    shots_max, size = 3, 2 * len(PNG) + len(OLD) + 2  # a pair and one after alone fit; two pairs do not
    monkeypatch.setattr(visual, "MAX_SHOTS", shots_max)
    monkeypatch.setattr(visual, "MAX_BYTES", size)
    base = sdk_adapter.Session(
        kind=StepKind.REVIEW,
        worktree=tmp_path,
        session_id="",
        message="",
        resume=False,
        policy=Policy(tmp_path, write=False),
        observe=lambda: tools.Worktree("h", "h"),
        checks=(),
    )
    made = judges.reviews(base, c, "h", judges.Capture(shots, out, old, ((), ()), ()))
    attached = [[(a["displayName"], len(base64.b64decode(a["data"]))) for a in m.attachments] for m in made]
    assert len(made) > 1
    for names in attached:
        assert len(names) <= shots_max
        assert sum(n for _, n in names) <= size
        stems = {name.removesuffix("-before.png") for name, _ in names if name.endswith("-before.png")}
        assert stems <= {name.removesuffix(".png") for name, _ in names}  # each before beside its after
    assert sorted(name for names in attached for name, _ in names) == sorted(
        [s.file for s in shots] + [f.replace(".png", "-before.png") for f in files]
    )
    assert [m.observe().changed for m in made] == [
        tuple(name for name, _ in names if not name.endswith("-before.png")) for names in attached
    ]


def test_a_judge_without_a_verified_verdict_runs_again_with_the_capture(flow):
    done = processes.Termination(confirmed=True)
    flow.review.design = lambda cfg: Run(cfg.session_id, ending="error", termination=done)
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    [kept] = after.visual_rounds
    assert (kept.verdicts[1].verdict, kept.verdicts[1].usage_verified, kept.outcome) == (None, False, None)
    assert kept.blind == {"home-1280-A.png": "after", "home-1920-A.png": "after", "home-2400-A.png": "after"}
    assert (after.visual, after.outcome.exit) == (None, Exit.RETRY)  # the outage's own retry, under its budget
    flow.review.design = lambda cfg: designed(cfg).__class__(**{**vars(designed(cfg)), "first": None})
    runner._visual(flow.store, Lock("c1"), after, flow.clone)  # noqa: SLF001
    again = flow.store.read("c1")
    assert (again.visual.passed, again.outcome.exit, again.outcome.cause) == (False, Exit.RETRY, decision.AGAIN)


def test_a_judge_that_fails_keeps_its_whole_error_in_its_verdict_and_journal(flow, whole_error):
    """#895 K4: the correctness judge's session error is its verdict's reason and its step's detail, whole."""
    done = processes.Termination(confirmed=True)

    async def failing(cfg):
        if cfg.role == "design-judge":
            return await flow.review(cfg)
        return Run(cfg.session_id, ending="error", detail=whole_error, termination=done)

    flow.mp.setattr(runner.sdk_adapter, "run", failing)
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    [kept] = flow.store.read("c1").visual_rounds
    assert (kept.verdicts[0].lens, kept.verdicts[0].reason) == ("correctness", whole_error)
    step = next(e for e in flow.store.events("c1") if e.get("event") == "step" and e.get("kind") == "visual-review")
    assert step["detail"] == whole_error


@pytest.mark.parametrize("lens", ["correctness", "design"])
def test_a_judge_without_a_verdict_is_run_again_with_its_whole_reason(lens, whole_error):
    """#895 K4: judges :297/:330 keep the session's whole detail, and decision.again repeats it whole."""
    failed = Run("s", ending="error", detail=whole_error, termination=processes.Termination(confirmed=True))
    role = carried.MODELS["design-judge" if lens == "design" else "reviewer"]
    verdict = judges.design([failed], [], role, NOW) if lens == "design" else judges.correctness([failed], role, NOW)
    assert verdict.reason == whole_error
    kept = VisualRound(number=2, head="a" * 40, tree="b" * 40, verdicts=[verdict], at=NOW)
    reason = f"visual review round 2 has no verified verdict from {lens}: {whole_error}"
    assert decision.again(kept).reason == reason


@pytest.mark.parametrize(
    ("correct", "setting", "conflicts", "ends"),
    [
        ("pass", "back", (), (StepKind.BUILD, ["design"])),  # back by the setting, with the design findings
        ("pass", "ask", (), (StepKind.CHECK, [])),  # the owner decides
        ("fix", "back", (), (StepKind.BUILD, ["correctness", "design"])),
        ("fix", "ask", (), (StepKind.BUILD, ["correctness"])),  # the design fail waits for the next round
        ("pass", "back", ("home", "home"), (StepKind.CHECK, [])),  # a conflict is the owner's, never the builder's
        ("fix", "back", ("home", "home"), (StepKind.CHECK, [])),  # whatever the verdicts
        ("pass", "pass", ("home", "home"), (StepKind.CHECK, [])),  # both verdicts pass: the conflicts alone ask
        ("pass", "pass", ("owner-1",), (StepKind.CHECK, [])),  # his own criterion is withdrawn, never amended
    ],
)
def test_the_verdict_matrix_routes_a_design_fail_by_the_setting(flow, correct, setting, conflicts, ends):
    """*setting* "pass" keeps the setting "back" and lets the design judge pass."""
    step, sent = ends
    looks, setting = ("pass", "back") if setting == "pass" else ("fail", setting)
    assert (
        flow.store.save(
            flow.store.config_path,
            config.Layer,
            lambda cur: cur.model_copy(update={"design_failures": setting}),
            "setup",
        )
        == ""
    )
    flow.review.verdict = correct
    problem = {"image": "home-1280-A.png", "problem": "cramped card", "rule": "Layout & Space", "severity": "P1"}
    clash = [
        {"image": "home-1280-A.png", "rule": "Color", "departs": d, "problem": f"clash {n}"}
        for n, d in enumerate(conflicts, 1)
    ]
    flow.review.design = lambda cfg: designed(
        cfg,
        looks,
        [problem] if "home-1280-A.png" in cfg.observe().changed and looks == "fail" else [],
        clash if "home-1280-A.png" in cfg.observe().changed else [],
    )
    if "owner-1" in conflicts:  # his comment on an earlier round, which this round is judged by
        mine = OwnerCriterion(id="owner-1", text="Keep the card airy", round=1, brief_version=1, at=NOW)
        flow.mp.setitem(globals(), "change", functools.partial(change, owner_criteria=[mine]))
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert (after.step.kind, after.visual_rounds[-1].outcome) == (step, "back" if step == StepKind.BUILD else "ask")
    detail = next((t.detail for t in after.plan.tasks if t.origin == "review"), "")
    has = {"correctness": "did not accept the screenshots" in detail, "design": "cramped card" in detail}
    assert [lens for lens, seen in has.items() if seen] == sent
    q, kept = loop.open_question(after), after.visual_rounds[-1]
    head = f"Do these pages look right? Delivery's visual review of round 1 at {kept.head[:7]} "
    if conflicts == ("owner-1",):  # no brief change takes it
        assert [o.id for o in q.options] == ["pass", "fail", "pause"]
        asked = "found a conflict with a criterion you set, so the merge waits on your Pass or Fail."
        assert q.headline == f"{head}{asked}"
        assert q.parts[-1].model_dump() == {"label": "Conflicts", "text": "1 with a criterion you set"}
        shaped(q, "correctness pass; design pass")
    if conflicts == ("home", "home"):  # the owner takes one of the two: its amendment cites that one alone
        asked = "found conflicts with the brief, so the merge waits on your Pass, Fail or a brief change."
        assert (q.headline, q.parts[-1].text) == (f"{head}{asked}", "2 with the brief")
        assert q.options[2].effect == (
            "The shaper drafts a brief amendment for the one conflict you pick, and a challenger judges it; once it "
            "applies, the visual check runs again. The pages are not sent back to be fixed."
        )
        shaped(q)
        assert [o.id for o in q.options] == ["pass", "fail", "amend", "pause"]
        took = AnswerItem(at=NOW, question=q.id, option="amend", text="conflict-2", round=kept.number)
        moved = after.model_copy(deep=True)  # a reshape since: the Change no longer waits on the round's question
        moved.outcome = None
        dropped: list = []
        stale, _ = loop.schedule(moved, [took], NOW, dropped=dropped)
        moved_on = f"the Change moved on since question {q.id} asked"
        assert (stale.amendments, [why for _i, why in dropped]) == ([], [moved_on])
        taken, _ = loop.schedule(after, [took], NOW)
        [a] = taken.amendments
        assert ("clash 2" in a.reason, "clash 1" in a.reason, taken.amending is not None) == (True, False, True)


def test_a_fail_proposes_only_what_a_failing_judge_found_the_change_introduced_worth_a_fix() -> None:
    def found(n: int, severity: str | None, *, introduced: bool | None) -> JudgeFinding:
        return JudgeFinding(
            id=f"design-{n}", state="home", width=1280, text=f"problem {n}", severity=severity, introduced=introduced
        )

    made = [
        found(1, "P1", introduced=True),
        found(2, "P3", introduced=True),
        found(3, "P0", introduced=False),
        found(4, "P2", introduced=None),
        found(5, "P3", introduced=True).model_copy(update={"rule": "owner-1"}),
    ]
    design = JudgeVerdict(lens="design", verdict="fail", usage_verified=True, findings=made)
    note = JudgeFinding(id="correctness-1", state="home", text="wraps late")
    correct = JudgeVerdict(lens="correctness", verdict="pass", usage_verified=True, findings=[note])
    kept = VisualRound(
        number=1, head="a" * 40, tree="b" * 40, states={"home": 1}, widths=[1280], pack="p",
        design_failures="back", verdicts=[correct, design], at=NOW,
    )  # fmt: skip
    assert decision.proposed(kept) == ["design-1", "design-4", "design-5"]  # an owner's criterion, never polish
    passed = tools.ReviewResult.model_construct(verdict="pass", findings=[])
    route, sent = decision.route(kept, [], passed, broken=False)
    assert (route, [line.rsplit(": ", 1)[1] for line in sent]) == ("back", ["problem 1", "problem 4", "problem 5"])
    polish = kept.model_copy(update={"verdicts": [correct, design.model_copy(update={"findings": made[1:3]})]})
    assert decision.route(polish, [], passed, broken=False) == ("ask", [])  # nothing to fix: the owner looks
    clash = JudgeConflict(id="conflict-1", state="home", rule="Color", departs="home", text="the brief's grey")
    torn = kept.model_copy(update={"verdicts": [correct, design.model_copy(update={"conflicts": [clash]})]})
    assert decision.route(torn, [], passed, broken=False) == ("ask", [])  # the owner settles a conflict
    route, sent = decision.route(torn, ["home at 1280px: no screenshot"], passed, broken=True)
    assert route == "back"
    assert not any("the brief's grey" in line for line in sent)  # a broken round goes back without it


def test_the_owner_decides_a_round_with_pass_or_fail_bound_to_its_capture(flow):
    flow.review.verdict = "unsure"
    c = checking(flow.store, flow.clone)
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    asked = flow.store.read("c1")
    q, kept = loop.open_question(asked), asked.visual_rounds[-1]
    assert (asked.visual.passed, asked.visual.doubts, [o.id for o in q.options]) == (
        False,
        ["home-1280.png: Is the greeting meant to wrap at 1280px?"],
        ["pass", "fail", "pause"],
    )
    assert not loop.ordinary(q)  # a Changes-page decision (T6)
    assert check.action(asked, live=False, paths={}) == "dispose"  # nothing relaunches before the owner answers
    client = TestClient(
        api.create_app(flow.store, "t", Host()), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    shown = {"question": q.id, "round": kept.number, "head": kept.head, "pack": kept.pack}
    refused = client.post("/api/next/changes/c1/answers", json={"question": q.id, "text": "hmm"})
    assert (refused.status_code, "choose one of" in refused.json()["detail"]) == (422, True)
    empty = client.post("/api/next/changes/c1/answers", json=shown | {"option": "fail"})
    assert (empty.status_code, "ticks a finding or says what is wrong" in empty.json()["detail"]) == (422, True)
    stale = client.post("/api/next/changes/c1/answers", json=shown | {"option": "pass", "pack": "older"})
    assert (stale.status_code, "changed since the page was shown" in stale.json()["detail"]) == (409, True)
    unknown = client.post("/api/next/changes/c1/answers", json=shown | {"option": "fail", "findings": ["design-9"]})
    assert (unknown.status_code, "design-9" in unknown.json()["detail"]) == (422, True)
    detail = client.get("/api/next/changes/c1").json()
    assert (detail["visual_round"]["number"], detail["owner_criteria"]) == (kept.number, [])
    assert detail["visual_round"]["proposed"] == decision.proposed(kept)  # what the page ticks for the owner
    passed, step = loop.schedule(asked, [AnswerItem(at=NOW, question=q.id, option="pass", round=kept.number)], NOW)
    assert (passed.visual_rounds[-1].decision.outcome, step) == ("pass", passed.step)
    flow.store.write(Lock("c1"), passed)
    base = carried.layer()  # the owner cleared the judges' overrides and widths after judging
    agents = {r: a for r, a in base.agents.items() if r not in {"reviewer", "design-judge"}}
    flow.mp.setattr(config, "BASE", base.model_copy(update={"agents": agents, "widths": None}))
    runner._visual(flow.store, Lock("c1"), passed, flow.clone)  # noqa: SLF001
    done = flow.store.read("c1")
    head = git(flow.clone, "rev-parse", "HEAD")
    assert (len(flow.review.calls), done.visual.passed, done.step.kind) == (1, True, StepKind.MERGE)
    assert (done.visual_rounds[-1].outcome, done.owner_criteria) == ("merge", [])  # a Pass comment is a note only
    assert merge.visual_ok(done, head, [])


def test_the_console_shows_a_round_and_decides_it_bound_to_its_capture(flow, capsys):
    """#676: the console decides a visual round with the page's checks, bound to what ``show`` printed."""
    flow.review.verdict = "unsure"
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    asked = flow.store.read("c1")
    q, kept = loop.open_question(asked), asked.visual_rounds[-1]
    made = [
        JudgeFinding(id="design-1", state="home", width=1280, text="cramped card", severity="P1", introduced=True),
        JudgeFinding(id="design-2", state="home", width=1280, text="old gap", severity="P3", introduced=False),
    ]
    kept.verdicts = [
        JudgeVerdict(lens="correctness", verdict="unsure", reason="does it wrap?", usage_verified=True),
        JudgeVerdict(lens="design", verdict="fail", findings=made, usage_verified=True),
    ]
    flow.store.write(Lock("c1"), asked)
    assert decision.proposed(kept) == ["design-1"]  # what the page ticks for the owner
    flow.mp.setattr(cli.Store, "open", lambda *_a, **_k: flow.store)

    def said(*args: str) -> int:
        return cli.main(["--repo", str(flow.clone), *args])

    def inbox() -> int:
        with flow.store.db.read() as db:
            return db.execute("SELECT count(*) FROM inbox").fetchone()[0]

    assert said("show", "c1") == 0
    shown = capsys.readouterr().out
    assert kept.pack
    bound = ["--round", str(kept.number), "--head", kept.head, "--pack", kept.pack]
    for line in (
        f"visual round {kept.number} at {kept.head}, pack {kept.pack}",
        "correctness unsure: does it wrap?",
        "[x] design-1 P1 introduced home at 1280px: cramped card",
        "[ ] design-2 P3 existing home at 1280px: old gap",
        f"answer with {' '.join(bound)}; a Fail adds --finding ID or --text",
    ):
        assert line in shown
    failing = ["answer", "c1", "--question", q.id, "--option", "fail", *bound]
    assert (said(*failing), inbox()) == (1, 0)
    assert "ticks a finding or says what is wrong" in capsys.readouterr().err
    stale = [*failing[:-1], "older", "--finding", "design-1"]
    assert (said(*stale), inbox()) == (1, 0)
    assert "changed since the page was shown" in capsys.readouterr().err
    assert said(*failing, "--finding", "design-1", "--finding", "design-2", "--text", "More air") == 0
    c, _ = flow.store.fold(Lock("c1"), "c1", NOW)
    owner = c.visual_rounds[-1].decision
    assert (owner.outcome, owner.findings) == ("fail", ["design-1", "design-2"])


def test_a_fail_sends_the_ticked_findings_back_and_its_comment_becomes_a_criterion_until_withdrawn(flow):
    flow.review.verdict = "unsure"
    problem = {"image": "home-1280-A.png", "problem": "cramped card", "rule": "Layout & Space", "severity": "P2"}
    flow.review.design = lambda cfg: designed(
        cfg, "unsure", [problem] if "home-1280-A.png" in cfg.observe().changed else []
    )
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    asked = flow.store.read("c1")
    q, kept = loop.open_question(asked), asked.visual_rounds[-1]
    [ticked] = [f.id for v in kept.verdicts for f in v.findings]
    item = AnswerItem(at=NOW, question=q.id, option="fail", round=kept.number, findings=[ticked], text="More air")
    failed, _ = loop.schedule(asked, [item], NOW)
    flow.store.write(Lock("c1"), failed)
    runner._visual(flow.store, Lock("c1"), failed, flow.clone)  # noqa: SLF001
    back = flow.store.read("c1")
    fix = next(t for t in back.plan.tasks if t.origin == "review")
    assert (back.step.kind, back.visual_rounds[-1].outcome) == (StepKind.BUILD, "back")
    assert (back.visual.doubts, "owner: More air" in back.visual.findings) == ([], True)  # decided: nothing open
    assert ("cramped card" in fix.detail, "owner: More air" in fix.detail) == (True, True)
    planned = next(t for t in back.plan.tasks if t.origin != "review")
    told, plain = (step_input.build(back, t, flow.clone, []) for t in (fix, planned))
    assert (step_input.OWNER_NOTE in told, step_input.OWNER_NOTE in plain) == (True, False)  # TD-340: or held
    assert "unless it contradicts a criterion or non-goal of the approved brief" in step_input.OWNER_NOTE
    assert "`ask_question`" in step_input.OWNER_NOTE
    [criterion] = back.owner_criteria
    assert (criterion.id, criterion.text, criterion.round) == ("owner-1", "More air", kept.number)
    later = step_input.visual(back, [("home", 1280, "home-1280.png")])
    assert "owner-1: More air" in later  # every later review checks it
    assert "An owner's criterion that contradicts the brief or a state's expectation is no finding" in later
    client = TestClient(
        api.create_app(flow.store, "t", Host()), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    assert client.post("/api/next/changes/c1/criteria/owner-1/withdraw").status_code == 200
    withdrawn, _ = flow.store.fold(Lock("c1"), "c1", NOW)
    assert withdrawn.owner_criteria[0].withdrawn_at is not None
    assert "owner-1" not in step_input.visual(withdrawn, [("home", 1280, "home-1280.png")])
    assert client.post("/api/next/changes/c1/criteria/owner-9/withdraw").status_code == 404


def test_a_failed_check_s_note_is_used_as_written_unless_it_contradicts_the_brief(tmp_path):
    change, note = Change(slug="c1", brief=Brief(version=1)), "  No greeting.\n\n" + "x" * 1979 + "\nTail"
    fix = Task(id="t2", title="Fix: the check p1 failed for the owner", detail=note, origin="person-check")
    failed, plain = (step_input.build(change, t, tmp_path, []) for t in (fix, Task(id="t1", title="Add the logo")))
    assert (note in failed, step_input.OWNER_NOTE in failed, step_input.OWNER_NOTE in plain) == (True, True, False)


def test_a_decision_never_passes_a_capture_of_another_head(flow):
    flow.review.verdict = "unsure"
    c = checking(flow.store, flow.clone)
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    asked = flow.store.read("c1")
    kept = asked.visual_rounds[-1]
    item = AnswerItem(at=NOW, question=asked.outcome.question, option="pass", round=kept.number)
    passed, _ = loop.schedule(asked, [item], NOW)
    flow.store.write(Lock("c1"), passed)
    commit(flow.clone, "web/app.css", "moved\n")
    flow.review.verdict = "pass"
    runner._visual(flow.store, Lock("c1"), passed, flow.clone)  # noqa: SLF001
    assert len(flow.review.calls) == 2  # captured and judged again at the new head
    assert flow.store.read("c1").visual_rounds[-1].number == kept.number + 1


def test_a_changes_before_screenshots_fix_its_widths_so_every_after_shot_has_its_pair(flow):
    c = checking(flow.store, flow.clone)
    c.before = VisualResult(head="b", tree="t", files=["home-1280.png"], widths=[1280], at=NOW)
    flow.store.write(Lock("c1"), c)
    assert (
        flow.store.save(
            flow.store.config_path,
            config.Layer,
            lambda cur: cur.model_copy(update={"widths": [1600]}),
            "setup",
        )
        == ""
    )
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    assert (flow.widths, flow.store.read("c1").visual.files) == ([[1280]], ["home-1280.png"])


def test_a_capture_is_judged_from_png_blob_attachments_and_passes(flow):
    c = checking(flow.store, flow.clone)
    runner._visual(flow.store, Lock("c1"), c, flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert flow.seen == ["http://127.0.0.1:4173"]
    assert (after.visual.passed, after.visual.files) == (True, ["home-1280.png", "home-1920.png", "home-2400.png"])
    cfg = flow.review.calls[0]
    assert [(a["type"], a["mimeType"], a["displayName"]) for a in cfg.attachments] == [
        ("blob", "image/png", "home-1280.png"),
        ("blob", "image/png", "home-1920.png"),
        ("blob", "image/png", "home-2400.png"),
    ]
    assert base64.b64decode(cfg.attachments[0]["data"]) == PNG
    assert "The greeting is centred" in cfg.message
    head = git(flow.clone, "rev-parse", "HEAD")
    assert (flow.store.visual_dir("c1", head) / "home-2400.png").read_bytes() == PNG
    assert merge.visual_ok(after, head, [])
    st = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None))  # noqa: SLF001
    args = {"verdict": "pass", "findings": [], "covered_paths": ["home-1280.png"]}
    reply = st._handle(st.cfg.submit, SimpleNamespace(arguments=args))  # noqa: SLF001
    assert "home-1920.png" in str(reply)
    assert st.run.payload is None
    assert (
        flow.store.save(
            flow.store.config_path,
            config.Layer,
            lambda cur: cur.model_copy(update={"widths": [1600]}),
            "setup",
        )
        == ""
    )
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    assert (flow.widths, flow.store.read("c1").visual.files) == (
        [[1280, 1920, 2400], [1600]],
        ["home-1600.png"],
    )


@pytest.mark.parametrize("said", ["pass", "unsure"])
def test_a_round_whose_judge_model_is_unknown_is_accepted_whole_or_run_again(flow, whole_error, said):
    """D-01M6Q4B6VV4Z05WFQ1BD4X95HJ: the environment created again keeps the round's "before" only for the waiver.

    Accepted, a passing round merges without being judged again; an unsure one goes to the owner. The judge's doubts
    show in the Verdicts part; its model diagnostic, past any cap, whole and once in the details.
    """
    c = checking(flow.store, flow.clone)
    c.before = VisualResult(head="base", tree="t", at=NOW)  # the round's "before", without pictures
    flow.store.write(Lock("c1"), c)
    plain, flow.review.verdict = flow.review.__call__, said
    diagnostic = f"model unknown: {whole_error}"
    doubt = "home-1280.png: Is the greeting meant to wrap at 1280px?" if said == "unsure" else ""
    reason = "; ".join(filter(None, [doubt, diagnostic]))

    async def unread(cfg):
        run = await plain(cfg)
        if cfg.role != "design-judge":  # only the correctness judge's model stays unproven
            run.usage_unread = whole_error
        return run

    def apart(q):  # the diagnostic in the details alone; the doubts in the Verdicts part
        assert q.details == f"correctness: {diagnostic}"
        assert [whole_error in x for x in (q.headline, *(p.text for p in q.parts))] == [False] * (1 + len(q.parts))
        judged = f"correctness unsure ({doubt})" if doubt else "correctness pass"
        assert {p.label: p.text for p in q.parts}["Verdicts"] == f"{judged}; design pass"

    flow.mp.setattr(runner.sdk_adapter, "run", unread)
    runner._step(flow.store, Lock("c1"), c, c.step, flow.clone)  # noqa: SLF001
    asked = flow.store.read("c1")
    q, kept = loop.open_question(asked), asked.visual_rounds[-1]
    assert (asked.outcome.exit, [o.id for o in q.options], kept.outcome, kept.waivable) == (
        Exit.ASK,
        ["accept", "retry"],
        "model",
        "ask" if doubt else "merge",
    )
    assert kept.verdicts[0].reason == reason  # the 800 cap holds the doubts alone
    assert whole_error in q.text
    shaped(q, "Its Pass or Fail results still decide what happens next.")
    apart(q)
    assert (asked.visual.passed, asked.visual.doubts) == (False, [f"correctness: {reason}"])
    assert check.action(asked, live=True, paths={}) == "dispose"  # no capture resumes before the owner answers
    assert [o.id for o in held.offered(flow.store, asked, q)] == ["accept", "retry"]
    accepted, _ = loop.schedule(asked, [AnswerItem(at=NOW, question=q.id, option="accept")], NOW)
    assert accepted.visual_rounds[-1].model_waived
    again, _ = loop.schedule(asked, [AnswerItem(at=NOW, question=q.id, option="retry")], NOW)
    for answered, kept in ((again, False), (accepted, True)):  # its environment, created again after the disposal
        before.reset(answered, git(flow.clone, "rev-parse", "HEAD"))
        assert (answered.before == asked.before, answered.before is None) == (kept, not kept)
    flow.store.write(Lock("c1"), accepted)
    runner._visual(flow.store, Lock("c1"), accepted, flow.clone)  # noqa: SLF001
    done = flow.store.read("c1")
    ends = "ask" if doubt else "merge"
    assert (len(flow.review.calls), done.visual.passed, done.visual_rounds[-1].outcome) == (1, not doubt, ends)
    if not doubt:
        return
    q = loop.open_question(done)
    assert ([o.id for o in q.options], q.cause) == (["pass", "fail", "pause"], decision.CAUSE)
    shaped(q, "did not end in a clear pass")
    apart(q)


def test_a_visual_accept_without_the_model_check_is_withdrawn_once_the_capture_moves(flow):
    c = checking(flow.store, flow.clone)
    plain = flow.review.__call__

    async def unread(cfg):
        run = await plain(cfg)
        run.usage_unread = "no usage report of the window named the step's model gpt-6-luna"
        return run

    flow.mp.setattr(runner.sdk_adapter, "run", unread)
    log = flow.store.log
    refused = PermissionError("Permission denied")  # as opening the store's directory raises it
    flow.mp.setattr(flow.store, "log", lambda *_a: (_ for _ in ()).throw(refused))
    with pytest.raises(PermissionError, match="Permission denied"):  # the gate is written before the runs are logged
        runner._step(flow.store, Lock("c1"), c, c.step, flow.clone)  # noqa: SLF001
    flow.mp.setattr(flow.store, "log", log)
    asked = flow.store.read("c1")
    q = loop.open_question(asked)
    assert (asked.visual_rounds[-1].outcome, [o.id for o in q.options]) == ("model", ["accept", "retry"])
    assert (
        flow.store.save(
            flow.store.config_path,
            config.Layer,
            lambda cur: cur.model_copy(update={"widths": [1600]}),
            "setup",
        )
        == ""
    )
    assert [o.id for o in held.offered(flow.store, asked, q)] == ["retry"]  # other widths: no accept
    assert (
        flow.store.save(
            flow.store.config_path,
            config.Layer,
            lambda cur: cur.model_copy(update={"widths": asked.visual_rounds[-1].widths}),
            "setup",
        )
        == ""
    )
    assert [o.id for o in held.offered(flow.store, asked, q)] == ["accept", "retry"]
    commit(flow.clone, "web/app.css", "moved\n")
    assert [o.id for o in held.offered(flow.store, asked, q)] == ["retry"]
    accepted, _ = loop.schedule(asked, [AnswerItem(at=NOW, question=q.id, option="accept")], NOW)
    flow.store.write(Lock("c1"), accepted)
    flow.mp.setattr(runner.sdk_adapter, "run", plain)
    runner._visual(flow.store, Lock("c1"), accepted, flow.clone)  # noqa: SLF001
    again = flow.store.read("c1")
    assert (len(flow.review.calls), again.visual_rounds[-1].number) == (2, 2)  # captured and judged again


def test_damaged_settings_stop_the_change_once_instead_of_crashing_each_runner(flow):
    c = checking(flow.store, flow.clone)
    flow.store.config_path.parent.mkdir(parents=True, exist_ok=True)
    flow.store.config_path.write_text("{not json")
    runner._step(flow.store, Lock("c1"), c, c.step, flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert (after.outcome.exit, after.stop.kind) == (Exit.STOP, ErrorKind.STATE)
    assert flow.review.calls == []


def test_a_session_whose_processes_remain_stops_on_them_even_with_its_usage_unread(flow):
    c = checking(flow.store, flow.clone)
    flow.review.termination = processes.Termination(confirmed=False, survivors=(7,))
    plain = flow.review.__call__

    async def unread(cfg):
        run = await plain(cfg)
        run.usage_unread = "the usage at the step's end could not be read (RuntimeError)"
        return run

    flow.mp.setattr(runner.sdk_adapter, "run", unread)
    runner._step(flow.store, Lock("c1"), c, c.step, flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert (after.outcome.exit, after.stop.reason) == (Exit.STOP, "termination unverified: processes 7 still present")


def test_only_a_screenshot_larger_than_one_review_takes_is_a_finding_and_keeps_its_errors(tmp_path):
    (tmp_path / "a.png").write_bytes(b"x" * (visual.MAX_BYTES + 1))
    (tmp_path / "b.png").write_bytes(b"x" * (visual.MAX_BYTES - 1))
    big = visual.Shot("home", 1280, "a.png", errors=(err("boom"),))
    shots = visual.oversize(tmp_path, [big, visual.Shot("about", 1280, "b.png")])
    assert [(s.file, s.error) for s in shots] == [
        ("", "state home at 1280px is over the 12 MB one review takes"),
        ("b.png", ""),
    ]
    assert shots[0].errors == (err("boom"),)


def test_a_capture_over_one_reviews_budget_is_judged_in_batches_by_both_judges(flow):
    flow.mp.setattr(judges, "batches", lambda images, **_k: [[i] for i in images])  # one image per session
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert [[a["displayName"] for a in c.attachments] for c in flow.review.calls] == [
        ["home-1280.png"],
        ["home-1920.png"],
        ["home-2400.png"],
    ]
    assert len(flow.review.designs) == 3
    assert (after.visual.passed, after.visual.files) == (True, ["home-1280.png", "home-1920.png", "home-2400.png"])


def test_the_launch_recipe_needs_a_clean_worktree_directory_and_a_local_url(tmp_path):
    def errors(dirty=(), **fields):
        base = {"directory": ".", "command": "npm run x", "ready_url": "http://127.0.0.1:{port}/", "summary": "ran"}
        return tools.check_recipe(tools.CheckRecipe(**base | fields), tools.Worktree("h", "h", dirty), tmp_path)

    assert errors(command="npm run preview --prefix /outside") == []
    assert errors(("a",))[0].startswith("changes: a edited; you may edit nothing without")
    assert errors(directory="../")[0].startswith("directory: ../ is not a directory in the worktree")
    assert errors(ready_url="https://example.com/")[0].startswith("ready_url: must be local")
    assert errors(ready_url="http://127.0.0.1:4173/")[0].startswith("ready_url: must be local with the `{port}`")


def test_a_visual_environment_is_disposed_on_stop_or_abandon_and_its_runner_crash_is_charged(flow):
    c = checking(flow.store, flow.clone)
    assert check.action(c, live=True, paths={}) == "keep"
    stopped = c.model_copy(update={"stop": Stop(kind=ErrorKind.LIVENESS, reason="r", action="a", resume="r", at=NOW)})
    assert check.action(stopped, live=True, paths={}) == "dispose"
    abandoned = c.model_copy(deep=True)
    abandoned.intent.abandoned_at = NOW
    assert check.action(abandoned, live=True, paths={}) == "dispose"
    rec = SimpleNamespace(started_at=NOW)
    assert host.disappeared(c, rec, NOW)
    person = c.model_copy(update={"env": c.env.model_copy(update={"check": "look"})})
    assert not host.disappeared(person, rec, NOW)


def test_a_missing_chromium_stops_with_the_install_command(flow):
    def missing(*_a, **_k):
        raise visual.BrowserMissingError(MISSING)

    flow.mp.setattr(visual, "CAPTURE", missing)
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert (after.outcome.exit, after.questions) == (Exit.STOP, [])  # Delivery's own problem: never a question
    assert "uv run playwright install chromium" in after.stop.reason
    assert after.stop.action == "Run the step again"
    assert (after.visual, flow.review.calls) == (None, [])


def test_a_failed_shot_skips_the_reviewer_and_becomes_a_repair_task(flow):
    flow.mp.setattr(visual, "CAPTURE", lambda *_a, **_k: [visual.Shot("home", 1280, error="/ answered 500")])
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert flow.review.calls == []
    assert (after.step.kind, after.visual.passed, after.visual.findings) == (
        StepKind.BUILD,
        False,
        ["home at 1280px: / answered 500"],
    )


def test_attachments_are_sent_with_the_first_message_only_when_present():
    sends = []

    async def send(message, **extra):
        sends.append((message, extra))

    for attached in ((), ({"type": "blob", "data": "eA==", "mimeType": "image/png", "displayName": "a.png"},)):
        session = SimpleNamespace(send=send)
        client = SimpleNamespace(create_session=lambda s=session, **_o: asyncio.sleep(0, s))
        cfg = sdk_adapter.Session(
            StepKind.REVIEW,
            Path(),
            "s1",
            "look",
            resume=False,
            policy=Policy(Path(), write=False),
            observe=tools.Worktree,
            checks=(),
            journal=sdk_adapter.Journal(event=lambda _e: None),
            attachments=attached,
        )
        st = sdk_adapter._Step(cfg, SimpleNamespace(call_soon_threadsafe=lambda *_: None))  # noqa: SLF001
        asyncio.run(sdk_adapter._open(client, st))  # noqa: SLF001
    assert sends == [("look", {}), ("look", {"attachments": [attached[0]]})]


# Visibility


class Host:
    maintenance = None
    wake = type("W", (), {"set": lambda _self: None})()
    record = None

    def activity(self, _slug):
        return Activity(host_up=True)


def test_the_screenshot_endpoint_serves_only_this_changes_recorded_files(tmp_path):
    store, head = Store(tmp_path / "store"), "a" * 40
    for slug, files in (("c1", ["home-1280.png"]), ("c2", ["home-1280.png", "other-1280.png"])):
        c = change(slug=slug)
        c.visual = VisualResult(head=head, tree="t", states={"home": 1}, files=files, passed=True, at=NOW)
        store.write(Lock(slug), c)
        folder = store.visual_dir(slug, head)
        folder.mkdir(parents=True)
        for f in files:
            (folder / f).write_bytes(PNG + slug.encode())
    (store.visual_dir("c1", head).parent / "secret-1280.png").write_bytes(b"secret")
    client = TestClient(
        api.create_app(store, "t", Host()), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"}
    )
    ok = client.get("/api/next/changes/c1/visual/home-1280.png")
    assert (ok.status_code, ok.headers["content-type"], ok.content) == (200, "image/png", PNG + b"c1")
    assert client.get("/api/next/changes/c1").json()["visual"]["files"] == ["home-1280.png"]
    for name in ("other-1280.png", "..%2Fsecret-1280.png", "%2E%2E%2Fsecret-1280.png", "..%2F..%2Fc2%2Fx.png"):
        assert client.get(f"/api/next/changes/c1/visual/{name}").status_code == 404
    assert client.get(
        "/api/next/changes/c1/visual/home-1280.png", headers={"authorization": "Bearer x"}
    ).status_code in {
        401,
        403,
    }


# One real capture


class _Missing:
    """Playwright stand-in whose launch fails per channel with the given errors."""

    def __init__(self, errors):
        self.errors, self.tried = errors, []
        self.chromium = SimpleNamespace(launch=self.launch)

    def launch(self, *, headless, channel):
        assert headless
        self.tried.append(channel)
        raise sync_api.Error(self.errors[channel])

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_the_installed_browser_is_tried_first_and_only_missing_browsers_fall_through(tmp_path, monkeypatch):
    gone = {"chrome": "Chromium distribution 'chrome' is not found at /x", "msedge": "… is not found at /y"}
    pw = _Missing(gone | {None: "Executable doesn't exist at /z; run playwright install"})
    monkeypatch.setattr(sync_api, "sync_playwright", lambda: pw)
    with pytest.raises(visual.BrowserMissingError):
        visual.capture("http://127.0.0.1:1", [HOME], tmp_path, (1280,))
    assert pw.tried == ["chrome", "msedge", None]
    pw = _Missing({"chrome": "Target page, context or browser has been closed"})
    with pytest.raises(sync_api.Error):  # another launch failure is not a missing browser
        visual.capture("http://127.0.0.1:1", [HOME], tmp_path, (1280,))
    assert pw.tried == ["chrome"]


class Preview(http.server.SimpleHTTPRequestHandler):
    """Serves the site folder, except /away, which redirects to another origin."""

    away = ""

    def do_GET(self):
        if self.path != "/away":
            super().do_GET()
            return
        self.send_response(302)
        self.send_header("Location", self.away)
        self.end_headers()


@pytest.mark.browser
def test_a_real_capture_of_a_local_page(tmp_path):
    site, elsewhere = tmp_path / "site", tmp_path / "elsewhere"
    site.mkdir()
    elsewhere.mkdir()
    (site / "index.html").write_text("<!doctype html><title>t</title><h1>Hallo, Ada!</h1>")
    (site / "long.html").write_text('<!doctype html><div style="height:7000px">long</div>')
    (elsewhere / "index.html").write_text("<!doctype html><h1>elsewhere</h1>")
    other = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(elsewhere))
    )
    away = f"http://127.0.0.1:{other.server_port}"
    handler = functools.partial(type("P", (Preview,), {"away": f"{away}/"}), directory=str(site))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    for each in (other, server):
        threading.Thread(target=each.serve_forever, daemon=True).start()
    states = [
        HOME,
        VisualState(name="gone", path="/missing", expect="nothing"),
        VisualState(name="away", path="/away", expect="nothing"),
        VisualState(name="long", path="/long.html", expect="nothing"),
    ]
    try:
        shots = visual.capture(
            f"http://127.0.0.1:{server.server_port}", states, tmp_path / "out", (1280, 1920), timeout_ms=5000
        )
    except visual.BrowserMissingError as exc:
        pytest.skip(f"no Chrome, Edge or Playwright Chromium: {exc}")
    finally:
        server.shutdown()
        other.shutdown()
    assert [(s.state, s.width, bool(s.file)) for s in shots] == [
        ("home", 1280, True),
        ("home", 1920, True),
        ("gone", 1280, False),
        ("gone", 1920, False),
        ("away", 1280, False),
        ("away", 1920, False),
        ("long", 1280, False),
        ("long", 1920, False),
    ]
    assert (tmp_path / "out" / "home-1920.png").read_bytes().startswith(b"\x89PNG")
    assert shots[2].error == "/missing answered 404"
    assert {s.error for s in shots[4:6]} == {
        f"state away left the preview ({away})"
    }  # a state that leaves is a finding
    assert all("over the 6000px cap" in s.error for s in shots[6:]), shots  # a page over the height cap is a finding


@pytest.mark.browser
def test_a_real_capture_records_console_and_page_errors_and_only_new_ones_fail(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    script = "<script>console.error('old warning'); {}</script>"
    (site / "index.html").write_text("<!doctype html><title>t</title><h1>Hi</h1>" + script.format(""))
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        before = visual.capture(url, [HOME], tmp_path / "before", (1280,), timeout_ms=5000)
        (site / "index.html").write_text(
            "<!doctype html><title>t</title><h1>Hi</h1>" + script.format("undefined_call();")
        )
        after = visual.capture(url, [HOME], tmp_path / "after", (1280,), timeout_ms=5000)
    except visual.BrowserMissingError as exc:
        pytest.skip(f"no Chrome, Edge or Playwright Chromium: {exc}")
    finally:
        server.shutdown()
    base = VisualResult(head="b", tree="t", files=["home-1280.png"], errors=list(before[0].errors), at=NOW)
    new, old = visual.classify(list(after[0].errors), base)
    assert [(e.kind, e.text) for e in old] == [("console", "old warning")]
    assert [e.kind for e in new] == ["page"]
    assert "undefined_call" in new[0].text


def test_a_capture_error_keeps_its_whole_text(flow, whole_error):
    def crash(*_a, **_k):
        raise RuntimeError(whole_error)

    flow.mp.setattr(visual, "CAPTURE", crash)
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    after = flow.store.read("c1")
    assert (after.outcome.exit, after.visual, flow.review.calls) == (Exit.RETRY, None, [])
    assert after.outcome.reason == f"capture failed: RuntimeError: {whole_error}"
    failed = subprocess.CalledProcessError(128, ["git", "rev-parse", "HEAD"], stderr=whole_error)

    def git_failed(_path):
        raise failed

    flow.mp.setattr(runner.worktree, "head", git_failed)
    runner._visual(flow.store, Lock("c1"), checking(flow.store, flow.clone), flow.clone)  # noqa: SLF001
    assert flow.store.read("c1").outcome.reason == f"capture failed: CalledProcessError: {failed}\n{whole_error}"
