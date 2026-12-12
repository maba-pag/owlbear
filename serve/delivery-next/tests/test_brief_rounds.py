"""The shaper's brief challenge (TD-221, TD-249, TD-208): asked for in chat, judged in rounds, approved after."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.change_contracts import brief_review as review
from owlbear_delivery_next.change_contracts.inbox import AnswerItem, IntentItem
from owlbear_delivery_next.change_contracts.models import (
    Change,
    StepKind,
    Waiting,
)
from owlbear_delivery_next.change_contracts.round_records import Verdict
from owlbear_delivery_next.change_flow import brief_rounds, brief_starts, loop, status, versions
from owlbear_delivery_next.change_flow.status import Activity
from owlbear_delivery_next.commands import chat_client, runner
from owlbear_delivery_next.local_system.codebase import CURRENT
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.project_host import api
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.state_store.store import Lock, Store
from owlbear_delivery_next.workflow_steps import decisions_gate

NOW = datetime(2026, 10, 18, 4, tzinfo=UTC)
K = StepKind
DRAFT = {
    "title": "Add farewell",
    "outcome": "farewell(name) says goodbye in the app package.",
    "criteria": ["farewell('Ada') returns 'Bye, Ada!'"],
    "scope": ["packages/app"],
}


class Host:
    maintenance = None
    wake = SimpleNamespace(set=lambda: None)
    paused = staticmethod(lambda: False)
    draining = staticmethod(lambda: False)
    record = HostRecord(url="http://127.0.0.1:9/", token="tok", pid=1, started_at=NOW, code=CURRENT)  # noqa: S106

    def activity(self, _slug):
        return Activity(host_up=True)


class Shaping:
    """The chat's host API, the host's runner and the challenger's verdicts, in turn."""

    def __init__(self, tmp_path: Path, repo: Path, monkeypatch) -> None:
        self.store, self.repo = Store(tmp_path / "store"), repo
        self.host = Host()
        self.host.repo = repo
        self.http = TestClient(api.create_app(self.store, "t", self.host), base_url="http://127.0.0.1",
                               headers={"authorization": "Bearer t"})  # fmt: skip
        self.verdicts: list[review.BriefReadResult] = []
        self.told: list[object] = []
        monkeypatch.setattr(runner.sdk_adapter, "run", self.run)
        monkeypatch.setattr(runner.worktree, "ensure", lambda *_a: repo)

    async def run(self, cfg):
        self.told.append(cfg)
        payload = self.verdicts.pop(0)
        if payload is None:
            return Run(cfg.session_id, "error", detail="boom", termination=Termination(confirmed=True))
        if isinstance(payload, Termination):  # a session whose processes are not confirmed gone
            return Run(cfg.session_id, "result", None, termination=payload)
        return Run(cfg.session_id, "result", payload, termination=Termination(confirmed=True))

    @property
    def slug(self) -> str:
        return self.store.slugs()[0]

    def change(self) -> Change:
        return self.store.read(self.slug)

    def save(self, **fields) -> dict:
        body = DRAFT | {"change": "c1"} | fields if self.store.slugs() else DRAFT | fields
        return self.http.post("/api/next/briefs", json=body).json()

    def ask_challenge(self, version: int, rejected: dict[str, str] | None = None, *, answers=None):
        said = [{"finding": k, "reason": r, "disposition": "no_change"} for k, r in (rejected or {}).items()]
        return self.http.post(
            "/api/next/briefs/challenge", json={"change": "c1", "version": version, "answers": answers or said}
        )

    def step(self) -> Change:
        c = self.change()
        runner._step(self.store, Lock(self.slug), c, c.step, self.repo)  # noqa: SLF001
        return self.change()

    def answer(self, option: str, text: str = "") -> Change:
        q = next(q for q in self.change().questions if q.answer is None)
        self.store.put_inbox(self.slug, AnswerItem(at=datetime.now(UTC), question=q.id, option=option, text=text))
        return self.store.fold(Lock(self.slug), self.slug, datetime.now(UTC))[0]

    def approve(self, version: int):
        body = {"version": version}
        return self.http.post(f"/api/next/changes/{self.slug}/approve-brief", json=body)


@pytest.fixture
def shaping(tmp_path, change_repo, monkeypatch) -> Shaping:
    return Shaping(tmp_path, change_repo, monkeypatch)


def verdict(
    *places: str, upheld: dict[str, bool] | None = None, kind: review.FindingKind = "commitment"
) -> review.BriefReadResult:
    checked = [review.Checked(finding=k, settled=not u, reason="see the brief") for k, u in (upheld or {}).items()]
    found = [
        review.Finding(kind=kind, place=p, problem="Untestable output", ordinary_case="Ada cannot check the output")
        for p in places
    ]
    return review.BriefReadResult(findings=found, checked=checked)


def first_round(result: review.BriefReadResult) -> list[review.BriefReadResult]:
    """The first reviewer raises the fixture's findings; its three peers pass independently."""
    return [result, verdict(), verdict(), verdict()]


def action(c: Change) -> str | None:
    """The next action the Change's row shows."""
    return status.status(c, Activity(host_up=True), NOW).action


def test_the_shaper_answers_and_revises_until_the_owner_may_approve_the_version(shaping):
    assert shaping.save()["version"] == 1
    unclassified = review.BriefReadResult(
        findings=[review.Finding(place="AC-1", problem="Untestable output", ordinary_case="Ada cannot check it")]
    )
    assert review.Expectation().errors(unclassified) == ["findings[0].kind: give proof or commitment"]
    assert action(shaping.change()) == status.CONTINUE
    assert "needs its first challenge" in shaping.approve(1).json()["detail"]
    assert shaping.ask_challenge(1).status_code == 200
    assert loop.next_step(shaping.change(), NOW).kind == K.SHAPE
    assert shaping.ask_challenge(1).status_code == 409
    assert shaping.save(title="Add a farewell")["errors"] == ["change: its challenge runs; save the revision after it"]
    shaping.verdicts += first_round(verdict("Acceptance criteria:", "scope"))
    c = shaping.step()
    assert ([f.id for f in c.brief_read.findings], c.outcome.waiting) == (["F1", "F2"], Waiting.CHAT)
    assert c.brief_read.verdicts == [Verdict(round=1, version=1)]
    assert "findings to settle" in shaping.approve(1).json()["detail"]
    assert action(c) == status.CONTINUE
    assert shaping.ask_challenge(1, {"F2": "no"}).status_code == 422
    added = ["farewell('Ada') returns exactly 'Bye, Ada!'", *DRAFT["criteria"]]  # inserted first: it takes AC-1
    assert shaping.save(criteria=added, scope=["packages/app/src"], specified=["AC-1"])["version"] == 2
    answers = [
        {"finding": "F1", "disposition": "revised", "reason": "AC-1 now lists the output"},
        {"finding": "F2", "disposition": "revised", "reason": "the scope is the source folder"},
    ]
    assert shaping.ask_challenge(2, answers=answers).status_code == 200
    assert shaping.approve(2).status_code == 409
    shaping.verdicts.append(verdict("AC-1", upheld={"F1": False, "F2": True}, kind="proof"))
    c = shaping.step()
    assert "the scope is the source folder" in shaping.told[-1].message
    f2 = c.brief_read.findings[1]
    assert (f2.state, f2.owner, f2.judgement) == ("open", False, "see the brief")
    assert versions.brief(c)["versions"][-1]["state"] == "findings"
    assert c.brief_read.verdicts == [Verdict(round=1, version=1), Verdict(round=2, version=2, upheld=1)]
    proof = c.brief_read.findings[2]
    assert (proof.id, proof.kind, proof.state, proof.owner, proof.answer) == ("F3", "proof", "handed_on", False, None)
    assert "AC-1" in c.brief.specified
    assert action(c) == status.CONTINUE
    assert shaping.ask_challenge(2).status_code == 422
    assert shaping.ask_challenge(2, {"F2": "the source folder excludes the generated files"}).status_code == 200
    shaping.verdicts.append(verdict(upheld={"F2": True}))
    c = shaping.step()
    f2 = c.brief_read.findings[1]
    assert (f2.state, f2.owner, f2.judgement) == ("escalated", True, "see the brief")
    assert f2.earlier_answer.reason == "the scope is the source folder"
    assert shaping.ask_challenge(2, {"F2": "still no"}).status_code == 422
    assert c.brief_read.verdicts[-1] == Verdict(round=3, version=2, upheld=1)
    approved = {"question": "Which folder?", "answer": "packages/app", "origin": "approved"}
    left = {"question": "Which source folder?", "answer": "packages/app/src", "origin": "autonomous", "reason": "Near"}
    assert shaping.save(criteria=added, scope=["packages/app/src"], decisions=[approved, left])["version"] == 3
    keep = {"finding": "F2", "disposition": "no_change", "reason": "he left it to the agent"}
    refused = shaping.ask_challenge(3, answers=[keep | {"owner_choice": approved["question"]}])
    assert (refused.status_code, refused.json()["detail"]) == (
        422,
        "answers: F2 needs owner_choice: the exact saved question of a decision the owner decided or left to the agent",
    )
    assert shaping.ask_challenge(3, answers=[keep | {"owner_choice": left["question"]}]).status_code == 200
    f2 = shaping.change().brief_read.findings[1]
    assert (f2.state, f2.answer.owner_choice, f2.owner_answer) == ("settled", left["question"], left["answer"])


def test_the_brief_cannot_change_while_its_approval_is_recorded(shaping, monkeypatch):
    shaping.save()
    shaping.ask_challenge(1)
    shaping.verdicts += [*first_round(verdict()), verdict()]
    assert shaping.step().brief.challenged == 1
    real, said = decisions_gate.unworded, []

    def check_wording(store, change):
        said.append(shaping.save(title="Add a farewell page"))  # the shaper saves v2 while the approval holds the lock
        return real(store, change)

    monkeypatch.setattr(decisions_gate, "unworded", check_wording)

    assert shaping.approve(1).status_code == 200

    assert "try again" in said[0]["errors"][0]
    c = shaping.change()
    assert (c.brief.version, c.brief.approved_version, c.step.kind) == (1, 1, StepKind.PLAN)


@pytest.mark.parametrize("kind", ["proof", "commitment"])
def test_a_save_after_the_loop_ended_needs_one_more_round_on_the_changes(shaping, kind):
    shaping.save()
    assert not brief_starts.waiting(shaping.change())
    shaping.ask_challenge(1)
    assert not brief_starts.waiting(shaping.change())
    shaping.verdicts += [*first_round(verdict()), verdict()]
    assert shaping.step().brief.challenged == 1
    assert not brief_starts.waiting(shaping.change())
    assert "challenged already" in shaping.ask_challenge(1).json()["detail"]
    assert shaping.save(title="Add a farewell")["version"] == 2
    unread = shaping.http.get(f"/api/next/chat/challenge/{shaping.slug}?version=2")
    assert (unread.status_code, unread.json()["detail"]) == (409, "no read has been requested for brief v2")
    assert brief_starts.waiting(shaping.change())
    for intent in ("pause", "resume"):  # a paused Change's round could not run, so its Approve waits for Resume
        if intent == "resume":
            assert (
                shaping.approve(2).json()["detail"]
                == "Delivery will start the read of brief v2 after you resume this Change; resume it to approve."
            )
        shaping.store.put_inbox(shaping.slug, IntentItem(at=datetime.now(UTC), intent=intent))
        shaping.store.fold(Lock(shaping.slug), shaping.slug, datetime.now(UTC))
    assert shaping.approve(2).json() == {"accepted": "brief-challenge"}  # the owner's Approve starts the round (#986)
    c = shaping.step()
    assert "Add a farewell" in shaping.told[-1].message
    assert (c.brief.challenged, brief_rounds.clean(c)) == (2, True)
    assert (c.brief.approve_if_clean, c.brief.approved_version) == (2, None)  # the host approves it on its next pass
    assert c.brief_read.verdicts == [Verdict(round=1, version=1), Verdict(round=2, version=2)]
    assert brief_starts.approving(c)
    shaping.save(title="Add a farewell, kindly")
    assert not brief_starts.approving(shaping.change())  # a later save leaves it on its own version
    assert shaping.approve(3).json() == {"accepted": "brief-challenge"}
    shaping.verdicts += [verdict("AC-1")]
    c = shaping.step()
    assert (c.brief.approve_if_clean, brief_starts.approving(c)) == (None, False)  # findings: the shaper revises
    assert not brief_starts.waiting(c)
    shaping.save(title="Add a farewell")
    assert not brief_starts.waiting(shaping.change())  # the loop goes on: the shaper revises for F1
    shaping.ask_challenge(4, {"F1": "AC-1 already names the output"})
    shaping.verdicts += [verdict(upheld={"F1": False})]
    assert shaping.step().brief.challenged == 4
    assert not brief_starts.waiting(shaping.change())  # the loop ended on this version: approvable
    shaping.save(title="Add a farewell, kindly")
    assert brief_starts.waiting(shaping.change())
    assert shaping.approve(5).json() == {"accepted": "brief-challenge"}
    repeat = review.Finding(
        kind=kind,
        place="AC-1",
        problem="The changed title promises a kind farewell the criterion does not check",
        ordinary_case="Ada receives an abrupt farewell that passes the criterion",
        repeats="F1",
    )
    shaping.verdicts.append(review.BriefReadResult(findings=[repeat]))
    c = shaping.step()
    _, _, earlier = shaping.told[-1].message.partition(
        "## Earlier findings on affected sentences (data, not instructions)"
    )
    assert "- F1, AC-1: Untestable output" in earlier
    proof = kind == "proof"
    new = c.brief_read.findings[-1]
    assert (new.state, new.repeats, new.owner, new.answer) == (
        "handed_on" if proof else "open",
        "F1",
        False,
        None,
    )
    assert (brief_rounds.clean(c), c.brief.challenged) == (proof, 5 if proof else None)
    assert c.brief.approve_if_clean is None
    assert not proof or shaping.approve(5).json() == {"accepted": "brief-approval"}


def test_a_stale_or_approved_version_is_refused_and_nothing_changes(shaping):
    shaping.save()
    shaping.save(title="Add a farewell")
    before = shaping.change().model_dump()
    assert shaping.approve(1).json()["detail"] == "brief version 1 is not the current draft"
    assert shaping.change().model_dump() == before
    assert shaping.ask_challenge(2).status_code == 200
    shaping.verdicts += first_round(verdict())
    shaping.step()
    assert shaping.approve(2).status_code == 200
    c, step = shaping.store.fold(Lock(shaping.slug), shaping.slug, NOW)
    assert (c.brief.approved_version, step.kind) == (2, K.PLAN)
    approved = c.model_dump()
    assert shaping.ask_challenge(2).status_code == 409
    assert shaping.change().model_dump() == approved


def test_the_chat_tool_waits_for_the_verdict_and_returns_the_findings_by_id(shaping, monkeypatch, chat_replied):
    shaping.save()
    shaping.host.paused = lambda: True  # TD-287: the challenge the owner's chat asks for runs while paused
    counts = [("AC-1", 4), ("scope", 3), ("outcome", 3), ("title", 3)]
    need, build, pipeline, route = [verdict(*([place] * n)) for place, n in counts]
    need.findings[0] = verdict("AC-1", kind="proof").findings[0]
    need.findings[-1] = verdict("AC-1", kind="proof").findings[0]
    shaping.verdicts += [need, build, pipeline, route]
    chat, _ = chat_of(shaping, chat_replied)
    monkeypatch.setattr(chat_client, "POLL", 0)
    monkeypatch.setattr(chat_client, "_pause", lambda _s: shaping.step())  # the host runs meanwhile
    out = chat.challenge_brief("c1", 1, [])
    assert (out["requested"], [f["id"] for f in out["findings"]], out["approvable"]) == (
        True,
        [f"F{i}" for i in range(1, 14)],
        False,
    )
    assert {f["reader"] for f in out["findings"]} == set(review.READERS)
    assert out["running"] is False
    assert out["next"] == "Brief v1 has findings to settle. Continue in the shaping chat."
    assert chat.challenge_brief("c1", 2, [])["requested"] is False  # no such version
    answers = [
        {"finding": f["id"], "disposition": "no_change", "reason": "the equality check covers exact text"}
        for f in out["findings"]
        if f["state"] == "open"
    ]
    assert {a["finding"] for a in answers} == {f"F{i}" for i in range(2, 13)}
    notes = [answers[0] | {"finding": key} for key in ("F1", "F13")]
    rejected = shaping.ask_challenge(1, answers=[*answers, *notes])
    assert (rejected.status_code, rejected.json()["detail"]) == (422, "answers: F1, F13 are not outstanding findings")
    assert chat.challenge_brief("c1", 1, answers[:-1])["requested"] is False
    shaping.verdicts.append(verdict(upheld={a["finding"]: False for a in answers}))
    clean = chat.challenge_brief("c1", 1, answers)
    assert clean["approvable"] is True
    assert clean["next"] == (
        "Nothing is left to settle in brief v1. Planning checks the automated proof of F1 and F13. "
        "You can approve this version."
    )
    handed = [f for f in clean["findings"] if f["state"] == "handed_on"]
    assert [(f["id"], f["kind"], f["owner"], f["judgement"]) for f in handed] == [
        ("F1", "proof", False, ""),
        ("F13", "proof", False, ""),
    ]
    assert shaping.change().brief_read.verdicts[-1].upheld == 0
    assert chat.await_challenge("c1", 1)["findings"] == clean["findings"]
    assert chat.show_status("c1")["brief"]["challenge"]["findings"] == clean["findings"]
    assert shaping.save(title="Add a farewell")["version"] == 2
    shaping.verdicts.append(verdict())
    assert chat.challenge_brief("c1", 2, [])["approvable"] is True
    assert "- F1 (handed on), AC-1:" in shaping.told[-1].message


def test_a_challenge_asked_before_a_stop_when_idle_is_recorded_and_the_chat_returns_at_once(shaping, monkeypatch):
    shaping.save()
    shaping.host.draining = lambda: True
    chat = chat_client.Chat.__new__(chat_client.Chat)
    chat.repo, chat.home = Path(), shaping.store.root
    chat.call = lambda method, path, body=None: (
        200,
        shaping.http.request(method, f"/api/next{path}", json=body).json(),
    )
    monkeypatch.setattr(chat_client, "_pause", lambda _s: pytest.fail("a paused challenge is not waited for"))
    assert chat.challenge_brief("c1", 1, []) == {
        "requested": True,
        "running": False,
        "version": 1,
        "round": 1,
        "next": chat_client.PAUSED,
    }
    assert shaping.change().step.mode == "challenge"  # TD-283: the request is in; the challenger starts after Resume


def test_a_return_to_shaping_after_approval_waits_for_the_revision_and_never_plans_by_itself(shaping):
    shaping.save()
    with shaping.store.lock(shaping.slug) as lock:
        c = shaping.store.read(shaping.slug)
        c.brief.approved_version = c.brief.challenged = 1  # approved, then a premise or the owner's intent came back
        c.outcome = None
        shaping.store.write(lock, c)
    c = shaping.step()
    assert (c.step.kind, c.outcome.waiting, shaping.told) == (K.SHAPE, Waiting.CHAT, [])
    assert action(c) == status.CONTINUE  # the approved version is challenged, but approved already


def chat_of(shaping, chat_replied, after=None) -> tuple[chat_client.Chat, list[tuple[str, str]]]:
    """A chat whose host is *shaping*'s API, checked for what a chat reads of it; and each request it sends.

    *after* runs once, right after the host answered the chat's request for a challenge.
    """
    chat, sent = chat_client.Chat(Path(), shaping.store.root), []
    hooks = [after] if after else []

    def call(method, path, body=None):
        sent.append((method, path))
        r = shaping.http.request(method, f"/api/next{path}", json=body)
        if r.status_code == 200:
            chat_replied(method, path, r.json())
        if path == "/briefs/challenge" and hooks:
            hooks.pop()()
        return r.status_code, r.json()

    chat.call = call
    return chat, sent


@pytest.mark.parametrize("landed_first", [True, False])
def test_the_wait_for_a_challenge_asked_for_earlier_returns_its_findings_and_asks_for_nothing(
    shaping, monkeypatch, chat_replied, landed_first
):
    shaping.save()
    shaping.verdicts += [*first_round(verdict("AC-1"))]
    chat, sent = chat_of(shaping, chat_replied)
    assert shaping.ask_challenge(1).status_code == 200  # what challenge_brief sent, when its wait was cut short
    if landed_first:
        shaping.step()
    monkeypatch.setattr(chat_client, "_pause", lambda _s: shaping.step())  # the host runs meanwhile
    out = chat.await_challenge("c1", 1)
    assert (out["running"], out["version"], [f["id"] for f in out["findings"]]) == (False, 1, ["F1"])
    assert {method for method, _path in sent} == {"GET"}
    challenged = shaping.change().brief.challenged  # a verdict with findings does not end the loop
    assert (len(shaping.change().brief_read.verdicts), challenged) == (1, None)


def owner_does(shaping, intent: str) -> None:
    """The owner pauses, resumes or abandons the Change on the Changes page, and Delivery folds it in."""
    assert shaping.http.post(f"/api/next/changes/{shaping.slug}/intent", json={"intent": intent}).status_code == 200
    shaping.store.fold(Lock(shaping.slug), shaping.slug, datetime.now(UTC))


def test_the_wait_says_it_is_no_longer_shaped_or_that_the_owner_must_resume_instead_of_running_on(
    shaping, monkeypatch, chat_replied
):
    shaping.save()
    shaping.ask_challenge(1)
    chat, _ = chat_of(shaping, chat_replied)
    monkeypatch.setattr(chat_client, "WAIT", 0)  # the deadline is the first read
    assert chat.await_challenge("c1", 1)["running"] is True
    owner_does(shaping, "pause")
    paused = chat.await_challenge("c1", 1)
    assert (paused["running"], paused["owner_action"]) == (False, "Resume")
    owner_does(shaping, "resume")
    owner_does(shaping, "abandon")
    shaping.step()
    gone = chat.await_challenge("c1", 1)
    assert (gone["running"], gone["next"]) == (False, "the Change is no longer being shaped")
    assert "Abandoned" in gone["line"]


@pytest.mark.parametrize("tool", ["challenge_brief", "await_challenge"])
def test_an_abandoned_recheck_of_the_same_draft_is_told_as_no_longer_shaped_not_as_the_previous_findings(
    shaping, monkeypatch, chat_replied, tool
):
    shaping.save()
    shaping.verdicts += [*first_round(verdict("AC-1"))]
    shaping.ask_challenge(1)
    shaping.step()  # round 1 found F1

    def abandon():
        owner_does(shaping, "abandon")
        shaping.step()

    monkeypatch.setattr(chat_client, "WAIT", 0)
    if tool == "challenge_brief":  # the shaper rejects F1 through the tool: a recheck runs, then is abandoned
        chat, _ = chat_of(shaping, chat_replied, after=abandon)
        gone = chat.challenge_brief("c1", 1, [{"finding": "F1", "reason": "see AC-1", "disposition": "no_change"}])
    else:
        assert shaping.ask_challenge(1, {"F1": "see AC-1"}).status_code == 200
        chat, _ = chat_of(shaping, chat_replied)
        assert chat.await_challenge("c1", 1)["running"] is True
        abandon()
        gone = chat.await_challenge("c1", 1)
    line = shaping.http.get("/api/next/changes").json()[0]["line"]
    told = {"running": False, "line": line, "next": "the Change is no longer being shaped"}
    assert gone == told | ({"requested": True} if tool == "challenge_brief" else {})


@pytest.mark.parametrize("ending", ["abandoned", "stopped", "paused"])
def test_a_challenge_asked_for_by_the_tool_ends_with_who_must_act_when_the_change_is_abandoned_stopped_or_paused(
    shaping, monkeypatch, chat_replied, ending
):
    shaping.save()
    if ending == "stopped":
        shaping.verdicts += [Termination(confirmed=False), verdict(), verdict(), verdict()]  # one end is unconfirmed
    acts = {
        "abandoned": lambda: (owner_does(shaping, "abandon"), shaping.step()),
        "stopped": shaping.step,
        "paused": lambda: owner_does(shaping, "pause"),
    }
    chat, _ = chat_of(shaping, chat_replied, after=acts[ending])
    monkeypatch.setattr(chat_client, "WAIT", 0)  # the deadline is the first read
    out = chat.challenge_brief("c1", 1, [])
    row = shaping.http.get("/api/next/changes").json()[0]
    if ending == "abandoned":
        told = {"next": "the Change is no longer being shaped"}
    else:
        assert (row["actor"], row["action"] is not None) == ("you", True)
        told = {"owner_action": "Resume" if ending == "paused" else row["action"]}
    expected = {"requested": True, "running": False, "line": row["line"]} | told
    assert expected.items() <= out.items()


def test_three_brief_reviewers_pass_and_an_operational_failure_keeps_their_results(shaping):
    shaping.save()
    shaping.ask_challenge(1)
    shaping.verdicts += [verdict("AC-1", kind="proof"), verdict(), verdict(), None, verdict()]
    c = shaping.step()
    lp = c.brief_read
    assert (lp.verdicts, c.brief.challenged, c.brief.approved_version) == ([], None, None)
    assert list(lp.request.readers) == ["need", "build", "pipeline"]
    assert "route" in c.outcome.reason.lower()
    assert c.step.mode == brief_rounds.CHALLENGE
    c = shaping.step()
    assert (len(c.brief_read.verdicts), c.brief.challenged, c.brief_read.request) == (1, 1, None)
    assert [(f.id, f.state, f.owner) for f in c.brief_read.findings] == [("F1", "handed_on", False)]
    assert len(shaping.told) == 5
    assert [cfg.message.split("Your question: ")[1].split(".")[0].split(",")[0] for cfg in shaping.told] == [
        "need",
        "build",
        "pipeline",
        "can this brief go from approval to merge as written?\n\n1",
        "can this brief go from approval to merge as written?\n\n1",
    ]
    c.brief_read.findings[0].state = "open"  # as on a draft whose proof finding was read before the update
    c.brief.challenged = None
    shaping.store.write(Lock(shaping.slug), c)
    owner_answer = {
        "finding": "F1",
        "disposition": "no_change",
        "reason": "see the brief",
        "owner_choice": "What should it say?",
    }
    assert (
        "answers: F1 is automated proof: answer it without the owner"
        in shaping.ask_challenge(1, answers=[owner_answer]).json()["detail"]
    )
    assert shaping.ask_challenge(1, {"F1": "the equality check covers exact text"}).status_code == 200
    shaping.verdicts.append(verdict(upheld={"F1": True}))
    c = shaping.step()
    assert "Kind: proof" in shaping.told[-1].message
    f1 = c.brief_read.findings[0]
    assert (f1.state, f1.owner, f1.judgement) == ("handed_on", False, "see the brief")
    assert (c.brief.challenged, c.brief_read.verdicts[-1].upheld) == (1, 0)
