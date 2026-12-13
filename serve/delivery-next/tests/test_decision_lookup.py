"""Workers and lead chats read the complete decision list; a failed lookup never says none apply."""

import asyncio
import io
import json
import threading
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from owlbear_decisions import Decision, Link, LinkType, Origin, Scope, State, new_id, write
from owlbear_decisions.models import STATEMENT_LIMIT
from owlbear_delivery_next.change_contracts import chat_contract, decision_wording, exception_tools, pick_tools, tools
from owlbear_delivery_next.change_contracts.decision_records import Decision as ChangeDecision
from owlbear_delivery_next.change_contracts.models import Plan, Step, StepKind, Task
from owlbear_delivery_next.change_flow import loop
from owlbear_delivery_next.commands import chat_client, mcp_server, runner
from owlbear_delivery_next.local_system import codebase
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.local_system.processes import Termination
from owlbear_delivery_next.machine_host import app
from owlbear_delivery_next.machine_host.machine import Machine
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.runtimes import sdk_adapter, step_decisions
from owlbear_delivery_next.runtimes.session_result import Run
from owlbear_delivery_next.state_store import decision_store
from owlbear_delivery_next.state_store.store import Lock
from owlbear_delivery_next.workflow_steps import exception_chats, exceptions, lookup

AT = datetime(2026, 10, 22, 9, tzinfo=UTC)
PROJECT = "shop-site"
DONE = Termination(confirmed=True)
RECORD = HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=AT, code=codebase.CURRENT)  # noqa: S106


def make(**changes) -> Decision:
    fields = {
        "id": new_id(), "title": "Pages are plain HTML", "statement": "The pages are plain HTML with no build step.",
        "scope": Scope.PROJECT, "project": PROJECT, "origin": Origin.APPROVED, "actor": "shaper",
        "state": State.IN_FORCE, "created_at": AT, "topic": "pages",
    }  # fmt: skip
    return Decision(**{**fields, **changes})


def fonts(**changes) -> Decision:
    return make(title="Fonts are local", topic="fonts", statement="Pages load no font from a CDN.", **changes)


def building(picking, **draft) -> None:
    """Approve a brief through its review loop and enter the build step."""
    picking.save(**draft)
    assert picking.ask(1).status_code == 200
    picking.verdicts.extend([tools.ReviewResult(verdict="pass")] * 4)
    picking.step()
    assert picking.approve(1).status_code == 200
    c = picking.approved()
    c.plan = Plan(tasks=[Task(id="t1", title="Add farewell", scope=["packages/app"], checks=["cd . && true"])])
    c.step = Step(kind=StepKind.BUILD, task="t1")
    picking.store.write(Lock(picking.slug), c)


def build(picking):
    c = picking.change()
    runner._step(picking.store, Lock(picking.slug), c, loop.next_step(c, AT), picking.repo)  # noqa: SLF001
    return picking.change()


def test_a_workers_lookup_in_an_sdk_step_reads_the_complete_list_answers_whole_and_spends_nothing(picking, monkeypatch):
    rule, other = picking.put(make()), picking.put(fonts())
    long_answer = " ".join(["Farewells use the first name only and never the family name,"] * 6)
    assert len(long_answer) > STATEMENT_LIMIT
    drafted = {"question": "Which name does a farewell use?", "answer": long_answer, "origin": "decided"}
    building(picking, decisions=[drafted])
    before = picking.change()
    own = before.brief.decisions[0]
    clarified = ChangeDecision(
        id=new_id(), title="Which language does the greeting use?", text="The greeting is in English.",
        origin="decided", at=AT,
    )  # fmt: skip
    before.decisions += [clarified, clarified.model_copy()]
    picking.store.write(Lock(picking.slug), before)
    said = []

    async def run(cfg):
        if cfg.role == tools.PICKER:
            return await picking.run(cfg)
        step = sdk_adapter._Step(cfg, asyncio.get_running_loop())  # noqa: SLF001
        (tool,) = [t for t in step.tools() if t.name == tools.LOOKUP]
        assert tool.is_terminal is False  # the worker's turn goes on
        reply = await tool.handler(SimpleNamespace(arguments={}))
        said.append(json.loads(reply.text_result_for_llm))
        return Run(cfg.session_id, "error", detail="stopped after its lookups", termination=DONE)

    monkeypatch.setattr(runner.sdk_adapter, "run", run)

    c = build(picking)

    (answer,) = said
    project_rows = [
        {"id": d.id, "title": d.title, "statement": d.statement, "scope": "project", "origin": "approved"}
        for d in sorted((rule, other), key=lambda d: d.id)
    ]
    own_whole = {"id": own.id, "title": own.question, "statement": long_answer, "scope": "change", "origin": "decided"}
    clarified_whole = {
        "id": clarified.id, "title": clarified.title, "statement": clarified.text,
        "scope": "change", "origin": "decided",
    }  # fmt: skip
    assert answer == {"decisions": [*project_rows, own_whole, clarified_whole]}
    assert c.spend.credits == 0.0
    assert not any(e.get("kind") == lookup.LABEL for e in picking.store.events(picking.slug))


class Blocked:
    """An admitted helper that waits until released, counting how many run at once."""

    def __init__(self, done: Run) -> None:
        self.done, self.release, self.entered, self.running, self.most = done, threading.Event(), [], 0, 0

    def __call__(self):
        self.running += 1
        self.most = max(self.most, self.running)
        self.entered.append(1)
        self.release.wait(10)
        self.running -= 1
        return {"verdicts": []}, self.done


def until(ready) -> None:
    end = time.monotonic() + 10
    while not ready():
        assert time.monotonic() < end
        time.sleep(0.01)


def test_a_second_call_while_one_runs_is_refused_as_busy(monkeypatch):
    work, logged = Blocked(Run("look", "result")), []
    monkeypatch.setattr(lookup.sessions, "logged", lambda *a: logged.append(a))
    asked_ = lookup.Asked(None, None, lambda: "change", answer=work)
    args = exception_tools.HELPER.model()
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(asked_, args)
        until(lambda: asked_.admitted == 1 and work.entered)
        assert json.loads(asked_(args)) == {"failed": lookup.BUSY}
        work.release.set()
        assert json.loads(first.result(10)) == {"verdicts": []}
    assert (work.most, logged) == (1, [])  # spend counts when the step settles


def test_a_steps_settlement_rejects_later_calls_waits_for_the_running_one_and_counts_its_run(monkeypatch):
    work, logged, change = Blocked(Run("look", "result")), [], ["taken at the start"]
    monkeypatch.setattr(lookup.sessions, "logged", lambda _s, _l, c, done, fields: logged.append((c, done, fields)))
    asked_ = lookup.Asked(None, None, lambda: change[0], answer=work)
    asked_.label = exceptions.JOB
    args = exception_tools.HELPER.model()
    with ThreadPoolExecutor(2) as pool:
        running = pool.submit(asked_, args)
        until(lambda: asked_.admitted == 1 and work.entered)
        change[0] = "the runner's now"  # a delivery replaced it
        settling = pool.submit(asked_.settled, lambda: "the step's run")
        until(lambda: not asked_.open)
        assert json.loads(asked_(args)) == {"failed": lookup.ENDED}
        assert not settling.done()  # settlement waits for the admitted call
        work.release.set()
        assert settling.result(10) == "the step's run"
        assert json.loads(running.result(10)) == {"verdicts": []}  # admitted before settlement: answered
    assert (len(work.entered), logged) == (1, [("the runner's now", work.done, {"kind": exceptions.JOB, "exit": "ok"})])


@pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
def test_a_started_exception_run_that_raises_reads_the_whole_error_and_frees_the_slot(monkeypatch, error):
    def broke(*_a):
        msg = "the judge's folder went away"
        raise error(msg)

    monkeypatch.setattr(exception_chats, "answer", broke)
    runs = exception_chats.Runs(None)
    raised = runs.start()
    if error is asyncio.CancelledError:
        with pytest.raises(error, match="folder went away"):
            runs.finish(raised, None)
    else:
        runs.finish(raised, None)
    said = {"failed": f"{error.__name__}: the judge's folder went away"}
    assert runs.read(raised) == {"running": False, "answer": said}
    assert runs.start() is not None


def test_a_chats_started_exception_run_is_read_by_id_and_refuses_a_second_start(picking, monkeypatch, chat_replied):
    route = "/api/next/chat/exceptions"
    body = {"path": str(picking.repo), "base": "main"}
    work, ids = Blocked(Run("judge", "result")), []
    original = exception_chats.Runs.start

    def start(runs):
        run_id = original(runs)
        if run_id is not None:
            ids.append(run_id)
        return run_id

    monkeypatch.setattr(exception_chats, "SLOT_WAIT", 0.05)
    monkeypatch.setattr(exception_chats.Runs, "start", start)
    monkeypatch.setattr(exception_chats, "answer", lambda *_a: work()[0])

    def read(run_id):
        response = picking.http.get(f"{route}/{run_id}")
        assert response.status_code == 200, response.text
        chat_replied("GET", str(response.url), response.json())
        return response.json()

    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(picking.http.post, route, json=body)
        try:
            until(lambda: work.entered)
            (run_id,) = ids
            assert read(run_id) == {"running": True}
            busy = picking.http.post(route, json=body)
            assert (busy.status_code, busy.json()["detail"]) == (
                409,
                "another exception judgment is running; try again",
            )
        finally:
            work.release.set()
        started = first.result(10)
    chat_replied("POST", str(started.url), started.json())
    assert started.json() == {"run_id": run_id}
    first_answer = {"running": False, "answer": {"verdicts": []}}
    assert read(run_id) == first_answer
    second_answer = {"verdicts": [{"place": "example.py:1"}]}
    monkeypatch.setattr(exception_chats, "answer", lambda *_a: second_answer)
    second = picking.http.post(route, json=body)
    assert second.status_code == 200, second.text
    second_id = second.json()["run_id"]
    assert second_id != run_id
    assert read(second_id) == {"running": False, "answer": second_answer}
    assert read(run_id) == first_answer
    gone = picking.http.get(f"{route}/nope")
    assert (gone.status_code, gone.json()["detail"]) == (
        404,
        "This host has no exception run nope; it restarted or dropped the answer.",
    )


class Answer(io.BytesIO):
    def __init__(self, data: bytes, status: int) -> None:
        super().__init__(data)
        self.status = status


class Loopback:
    """The chat server's opener, answered in-process by a host; it keeps each request's timeout."""

    def __init__(self, http: TestClient) -> None:
        self.http, self.waited, self.sent = http, [], []

    def open(self, request, timeout):
        self.waited.append(timeout)
        self.sent.append(request)
        url = urllib.parse.urlsplit(request.full_url)
        r = self.http.request(request.get_method(), f"{url.path}?{url.query}", content=request.data,
                              headers=dict(request.header_items()))  # fmt: skip
        if r.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, r.status_code, "", r.headers, io.BytesIO(r.content))
        return Answer(r.content, r.status_code)


def chat_tool(name: str, **args: object) -> dict:
    return asyncio.run(mcp_server.mcp.call_tool(name, args)).structured_content


def test_a_lead_chats_lookup_returns_project_and_global_rules_or_the_load_failure(picking, monkeypatch, chat_replied):
    rule, general = picking.put(make()), picking.put(fonts(scope=Scope.GLOBAL, project=""))
    chat = chat_client.Chat.__new__(chat_client.Chat)
    chat.repo, chat.home = picking.repo, picking.store.root
    opener = Loopback(picking.http)
    monkeypatch.setattr(chat_client.Chat, "record", lambda _self: RECORD)
    monkeypatch.setattr(chat_client, "_LOCAL", opener)
    monkeypatch.setitem(mcp_server._STATE, "chat", chat)  # noqa: SLF001 - the server's one chat
    found = chat_tool("lookup_decisions")
    chat_replied("GET", opener.sent[-1].full_url, found)
    monkeypatch.setattr(decision_store, "load", _raises(OSError("cannot read rules")))
    failed = chat_tool("lookup_decisions")

    assert found == {
        "decisions": [
            {"id": d.id, "title": d.title, "statement": d.statement, "scope": str(d.scope), "origin": "approved"}
            for d in (general, rule)
        ]
    }
    assert failed == {"failed": "OSError: cannot read rules"}
    assert [(r.get_method(), urllib.parse.urlsplit(r.full_url).path) for r in opener.sent] == [
        ("GET", "/api/next/chat/contract"),
        ("GET", "/api/next/decisions-in-force"),
        ("GET", "/api/next/decisions-in-force"),
    ]
    assert opener.waited == [15.0] * 3  # the host's chat contract once first, then each lookup's read


@pytest.fixture
def finite_instruction(shared_repo):
    shared = DataRepo(shared_repo[0])
    folder = shared.root / "owlbear"
    folder.mkdir()
    condition = "This one-off instruction is fulfilled once the acceptance report is published."
    binding = "For this delivery only, prepare and verify the specified acceptance evidence. " * 5 + condition
    explanation = "This explanatory deadline is not a binding completion condition."
    other = make(project="owlbear")
    rule = make(
        project="owlbear",
        title="Publish one acceptance report",
        aliases=("TD-999",),
        origin=Origin.DECIDED,
        actor="owner",
        source=decision_wording.PROMOTED,
        statement=decision_wording.short(binding),
        rationale=decision_wording.rationale(binding, explanation, force=True),
        consequences="Keep this delivery's acceptance evidence in its history.",
        links=(Link(type=LinkType.RELATED_TO, target=other.id),),
        read_back=AT.date().isoformat(),
    )
    assert condition not in rule.statement
    for d in (rule, other):
        write(d, folder)
    for git_args in (
        ("add", "--", "owlbear/decisions"),
        ("commit", "-qm", "seed"),
        ("push", "-q", "origin", "HEAD:refs/heads/main"),
    ):
        done = shared.git(*git_args)
        assert done.returncode == 0, done.stderr
    return shared, rule, other, condition, explanation, binding


def test_a_lead_completes_a_finite_owlbear_instruction_with_its_whole_binding_and_history(
    tmp_path, finite_instruction, monkeypatch
):
    shared, rule, other, condition, explanation, binding = finite_instruction
    head = shared.git("rev-parse", "HEAD").stdout.strip()
    before = rule.content()
    monkeypatch.setenv("OWLBEAR_DATA", str(shared.root))
    machine = Machine(RECORD)
    try:
        opener = Loopback(TestClient(app.create(machine), base_url="http://127.0.0.1"))
        monkeypatch.setattr(chat_client.OwlBear, "record", lambda _self: RECORD)
        monkeypatch.setattr(chat_client, "_LOCAL", opener)
        chat = chat_client.OwlBear(tmp_path)
        monkeypatch.setitem(mcp_server._STATE, "chat", chat)  # noqa: SLF001 - exercise the real chat transport
        args = {
            "decision": rule.id,
            "revision": rule.revision,
            "condition": condition,
            "evidence": "The fixture's acceptance report was published and its delivery checks passed.",
        }
        refused = chat_tool("complete_decision", **(args | {"condition": explanation}))
        assert refused["saved"] is False
        assert "condition" in refused["error"]
        assert shared.git("rev-parse", "HEAD").stdout.strip() == head

        machine.updating = "An update is in progress"
        fenced = chat_tool("complete_decision", **args)
        assert fenced["saved"] is False
        assert "An update is in progress" in fenced["error"]
        assert shared.git("rev-parse", "HEAD").stdout.strip() == head
        machine.updating = ""

        completed = chat_tool("complete_decision", **args)
        assert completed["saved"] is True
        (receipt,) = completed["receipts"]
        assert (receipt["committed"], receipt["published"], receipt["active"], receipt["conflict"]) == (
            True,
            True,
            False,
            False,
        )
        code, persisted = chat.call("GET", f"/decisions/{rule.id}")
        assert code == 200
        assert persisted["state"] == "spent"
        assert persisted["history"][0]["action"] == "complete"
        assert rule.id not in {d["id"] for d in chat_tool("find_decisions")["decisions"]}
        assert rule.id in {d["id"] for d in chat_tool("find_decisions", include_retired=True)["decisions"]}
    finally:
        machine.stop_all()

    kept = decision_store.load(shared, "owlbear").snapshot.get(rule.id).decision
    assert kept.state is State.SPENT
    assert decision_wording.whole(kept) == binding
    assert kept.content() == before | {"state": "spent", "rationale": kept.rationale}
    assert args["evidence"] in kept.rationale
    assert explanation in kept.rationale
    assert decision_store.load(shared, "owlbear").snapshot.active(other.id)
    requests = [r for r in opener.sent if r.full_url.endswith(f"/decisions/{rule.id}/complete")]
    assert requests
    assert all("/api/next/owlbear/decisions/" in r.full_url for r in requests)
    assert all(r.get_header(chat_contract.HEADER.capitalize()) == str(chat_contract.CHAT) for r in requests)
    assert all(r.get_header("X-owlbear-use") == "chat" for r in requests)
    assert shared.git("log", "-1", "--format=%s").stdout.strip() == f"decisions: complete {rule.id}"


def test_a_lead_chats_lookup_in_owlbears_workspace_goes_through_the_machine_hosts_mount(
    tmp_path, shared_repo, monkeypatch
):
    shared = DataRepo(shared_repo[0])
    own, general = make(project="owlbear"), fonts(scope=Scope.GLOBAL, project="")
    project = make(title="Invoices are PDF", statement="Invoices are sent as PDF.")
    for d, folder in ((own, "owlbear"), (general, ""), (project, PROJECT)):
        (shared.root / folder).mkdir(exist_ok=True)
        write(d, shared.root / folder)
    monkeypatch.setenv("OWLBEAR_DATA", str(shared.root))
    machine = Machine(RECORD)
    try:
        opener = Loopback(
            TestClient(app.create(machine), base_url="http://127.0.0.1", headers={"authorization": "Bearer t"})
        )
        monkeypatch.setattr(chat_client.OwlBear, "record", lambda _self: RECORD)
        monkeypatch.setattr(chat_client, "_LOCAL", opener)
        monkeypatch.setitem(mcp_server._STATE, "chat", chat_client.OwlBear(tmp_path))  # noqa: SLF001

        found = chat_tool("lookup_decisions")
    finally:
        machine.stop_all()

    assert found == {
        "decisions": [
            {"id": d.id, "title": d.title, "statement": d.statement, "scope": str(d.scope), "origin": "approved"}
            for d in (general, own)
        ]
    }
    assert [(r.get_method(), urllib.parse.urlsplit(r.full_url).path) for r in opener.sent] == [
        ("GET", "/api/next/chat/contract"),
        ("GET", "/api/next/owlbear/decisions-in-force"),
    ]
    assert opener.waited == [15.0] * 2  # the host's chat contract first, then the read


def unresolved_rule(kind, scope=Scope.PROJECT):
    bad = fonts(conflict=kind == "conflict", scope=scope, project="" if scope is Scope.GLOBAL else PROJECT)
    return (
        bad
        if kind == "conflict"
        else bad.model_copy(
            update={"links": (Link(type=LinkType.REFINES, target=bad.id),)},
        )
    )


@pytest.mark.parametrize(
    ("boundary", "scope", "invalid", "with_active"),
    [
        pytest.param("worker", Scope.PROJECT, "conflict", False, id="worker-project-conflict"),
        pytest.param("worker", Scope.GLOBAL, "link", True, id="worker-global-link-active"),
        pytest.param("chat", Scope.GLOBAL, "conflict", True, id="chat-global-conflict-active"),
        pytest.param("chat", Scope.PROJECT, "link", False, id="chat-project-link"),
    ],
)
def test_unresolved_scoped_authority_fails_the_whole_lookup(
    picking,
    boundary,
    invalid,
    with_active,
    scope,
):
    if with_active:
        picking.put(make())
    if boundary == "worker":
        building(picking)
    bad = unresolved_rule(invalid, scope)
    picking.put(bad)
    if boundary == "worker":
        answer = lookup.worker(picking.store, picking.change())
    else:
        answer = lookup.chat(picking.shared, PROJECT)

    assert answer.get("failed"), answer
    assert "decisions" not in answer
    assert {row["id"] for row in answer["unresolved"]} == {bad.id}
    assert all(set(row) == {"id", "title", "scope", "reason"} and row["reason"] for row in answer["unresolved"])


def test_an_archived_shaping_rules_binding_suffix_survives_every_consumer(picking):
    """Read an archived rule's whole wording in each consumer."""
    suffix = "Never retain payment-card numbers."
    text = "Notes use one table, sorted by date, with a header row and no merged cells. " * 4 + suffix
    assert STATEMENT_LIMIT < text.index(suffix) < len(text) <= 500
    rule = make(
        title="How are the notes stored?",
        statement=decision_wording.short(text),
        rationale=decision_wording.rationale(text, "From Change notes (approved)."),
        origin=Origin.DECIDED,
        actor="owner",
        source=f"Change notes, brief v1 approved {AT.isoformat(timespec='seconds')}",
        read_back=AT.date().isoformat(),
    )
    picking.put(rule)
    building(picking)
    c = picking.change()
    rule_id = rule.id
    view = decision_store.load(picking.shared, PROJECT)
    rule = view.snapshot.get(rule_id).decision
    assert len(rule.statement) <= STATEMENT_LIMIT
    assert suffix not in rule.statement
    assert text in rule.rationale

    answer = lookup.worker(picking.store, c)
    assert answer["decisions"][0]["statement"] == text, "worker"

    answer = lookup.chat(picking.shared, PROJECT)
    assert answer["decisions"][0]["statement"] == text, "chat"

    assert text in step_decisions.entry(rule), "context"


def test_a_running_workers_sdk_tool_reports_new_unresolved_authority_without_picker_spend(picking, monkeypatch):
    picking.put(make())
    building(picking)
    said, bad = [], unresolved_rule("conflict")

    async def run(cfg):
        if cfg.role == tools.PICKER:
            return await picking.run(cfg)
        picking.put(bad)
        step = sdk_adapter._Step(cfg, asyncio.get_running_loop())  # noqa: SLF001
        (tool,) = [t for t in step.tools() if t.name == tools.LOOKUP]
        reply = await tool.handler(SimpleNamespace(arguments={}))
        said.append(json.loads(reply.text_result_for_llm))
        return Run(cfg.session_id, "error", detail="stopped after lookup", termination=DONE)

    monkeypatch.setattr(runner.sdk_adapter, "run", run)
    c = build(picking)
    (answer,) = said
    assert answer["failed"]
    assert "decisions" not in answer
    assert {row["id"] for row in answer["unresolved"]} == {bad.id}
    assert picking.pickers() == []
    assert c.spend.credits == 0.0


def test_a_lead_chats_mcp_tool_preserves_failed_authority_and_unresolved_ids(picking, monkeypatch):
    picking.put(make())
    bad = picking.put(unresolved_rule("link"))
    chat = chat_client.Chat.__new__(chat_client.Chat)
    chat.repo, chat.home = picking.repo, picking.store.root
    monkeypatch.setattr(chat_client.Chat, "record", lambda _self: RECORD)
    monkeypatch.setattr(chat_client, "_LOCAL", Loopback(picking.http))
    monkeypatch.setitem(mcp_server._STATE, "chat", chat)  # noqa: SLF001

    answer = chat_tool("lookup_decisions")

    assert answer["failed"]
    assert "decisions" not in answer
    assert {row["id"] for row in answer["unresolved"]} == {bad.id}


@pytest.mark.parametrize("boundary", ["worker", "chat"])
def test_unresolved_authority_in_another_project_does_not_block_a_valid_scoped_lookup(picking, boundary):
    active = picking.put(make())
    if boundary == "worker":
        building(picking)
    folder = picking.shared.root / "elsewhere"
    folder.mkdir()
    write(make(project="elsewhere", conflict=True), folder)

    if boundary == "worker":
        answer = lookup.worker(picking.store, picking.change())
    else:
        answer = lookup.chat(picking.shared, PROJECT)

    assert [row["id"] for row in answer["decisions"]] == [active.id]
    assert "failed" not in answer


@pytest.mark.parametrize(("boundary", "invalid"), [("worker", "conflict"), ("chat", "link")])
def test_a_new_lookup_runs_after_the_owner_resolves_the_invalid_authority(picking, boundary, invalid):
    active = picking.put(make())
    if boundary == "worker":
        building(picking)
    bad = picking.put(unresolved_rule(invalid))

    def run():
        if boundary == "worker":
            return lookup.worker(picking.store, picking.change())
        return lookup.chat(picking.shared, PROJECT)

    failed = run()
    assert failed["failed"]
    write(
        bad.model_copy(update={"conflict": False, "links": ()}),
        picking.shared.root / PROJECT,
        expected_revision=bad.revision,
    )
    answer = run()
    assert {row["id"] for row in answer["decisions"]} == {active.id, bad.id}
    assert "failed" not in answer


def _raises(exc: Exception):
    def fail(*_a, **_k):
        raise exc

    return fail


@pytest.mark.parametrize("fails", ["load", "worker"])
def test_a_failed_lookup_answers_and_logs_whole(picking, monkeypatch, caplog, whole_error, fails):
    picking.put(make())
    building(picking)
    if fails == "load":
        unavailable = decision_store.DecisionsUnavailable(whole_error)
        unavailable.add_note("NOTE-MARK")
        monkeypatch.setattr(lookup.decision_store, "load", _raises(unavailable))
        failed = f"DecisionsUnavailable: {whole_error}\nNOTE-MARK"
    else:
        broke = RuntimeError(whole_error)
        broke.add_note(f"while reading the Change: OSError: {whole_error}")
        monkeypatch.setattr(lookup, "worker", _raises(broke))
        failed = f"RuntimeError: {whole_error}\nwhile reading the Change: OSError: {whole_error}"
    asked = lookup.Asked(picking.store, Lock(picking.slug), picking.change)

    with caplog.at_level("WARNING", logger=lookup.__name__):
        said = json.loads(asked(pick_tools.LookupArgs()))
        if fails == "load":
            assert lookup.chat(picking.shared, PROJECT) == {"failed": failed}

    assert said == {"failed": failed}
    (event,) = [e for e in picking.store.events(picking.slug) if e.get("event") == "lookup-failed"]
    assert event["reason"] == failed
    # Its own logger only: a test that ran earlier in this process can leave the root logger at INFO, and then
    # httpx's request lines are captured too.
    logged = [r.getMessage() for r in caplog.records if r.name == lookup.__name__]
    assert logged == ([f"decision lookup failed: {failed}"] if fails == "load" else [])
