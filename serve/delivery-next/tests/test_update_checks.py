"""Update checks (D-01M63CCVRK8ZKFENY9F4A2K11A, D-01M63CD5PR0D5Q5BJS9KTZHVY9): OwlBear at the start
and at its configured interval; a failure shows after two in a row; offline is unknown, never current."""

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from owlbear_delivery_next.local_system import codebase, data_repo, local_home
from owlbear_delivery_next.local_system.data_repo import DataRepo
from owlbear_delivery_next.machine_host import app, update_checks, versions
from owlbear_delivery_next.machine_host.machine import Machine
from owlbear_delivery_next.machine_host.update import Updater
from owlbear_delivery_next.machine_host.update_checks import CHECKS, Checks, Failed
from owlbear_delivery_next.project_host.host import HostRecord
from owlbear_delivery_next.settings.config import GlobalLayer, MachineValues
from owlbear_delivery_next.state_store import machine_settings
from owlbear_delivery_next.state_store.layers import update_layer

AUTH = {"authorization": "Bearer " + "t"}  # the token of the record below
FOUND = {"newer": False, "current": "v1", "latest": "v1", "detail": "", "channel": "minor"}


class Clock:
    def __init__(self) -> None:
        self.at = datetime(2026, 11, 2, 9, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.at

    def passes(self, hours: float) -> None:
        self.at += timedelta(hours=hours)


def stub() -> SimpleNamespace:
    """A machine for the checks alone: what they say, its stop and its update, which runs none."""
    machine = SimpleNamespace(say=lambda _line: None, stopping=threading.Event(), ending=False, busy=list)
    machine.updater = Updater(machine)
    return machine


def hours(shared: DataRepo, **each: int) -> None:
    """Set Global's update intervals."""
    values = {f"update_check_hours_{n}": h for n, h in each.items()}
    update_layer(
        shared.global_path,
        GlobalLayer,
        lambda layer: layer.model_copy(
            update={"machine": (layer.machine or MachineValues()).model_copy(update=values)}
        ),
    )


def shown(checks: Checks, name: str) -> dict:
    return next(u for u in checks.read()["updates"] if u["name"] == name)


def outcomes(monkeypatch, name: str, *each: dict | Failed) -> None:
    """*name*'s check answers *each* in turn; the installed version is v1."""
    monkeypatch.setitem(update_checks.INSTALLED, "owlbear", lambda: "v1")
    answers = iter(each)

    def check() -> dict:
        outcome = next(answers)
        if isinstance(outcome, Failed):
            raise outcome
        return outcome

    monkeypatch.setitem(CHECKS, name, check)


UNREACHED, REFUSED = (
    Failed("the versions could not be read", offline=True),
    Failed("the source answered 503", offline=False),
)
CURRENT = {"newer": False, "current": "v1", "latest": "v1", "detail": "", "channel": "minor"}
NEWER = {"newer": True, "current": "v1", "latest": "v2", "detail": "", "channel": "minor"}


def seen(checks: Checks, name: str, times: int) -> list[tuple]:
    said = []
    for _ in range(times):
        checks.start(name)
        u = shown(checks, name)
        said.append((u["state"], u["reason"], u["failures"], u["available"]))
    return said


@pytest.mark.usefixtures("intervals_unset")
def test_a_failure_shows_after_two_in_a_row_and_offline_is_never_current(monkeypatch):
    outcomes(monkeypatch, "owlbear", UNREACHED, UNREACHED, CURRENT, UNREACHED, CURRENT, REFUSED, REFUSED, NEWER)
    checks = Checks(stub(), Clock(), lambda work: work())
    assert seen(checks, "owlbear", 8) == [
        ("unknown", "", 1, False),  # one failure, none found before: unknown, its reason not yet shown
        ("unknown", "the versions could not be read", 2, False),  # offline twice: unknown with its reason
        ("current", "", 0, False),
        ("unknown", "", 1, False),  # offline after a success: unknown at once, never current (Sol F1)
        ("current", "", 0, False),
        ("current", "", 1, False),  # refused once: the last success stands
        ("failed", "the source answered 503", 2, False),
        ("newer", "", 0, True),
    ]
    assert Checks(stub()).read() == checks.read()  # kept across restarts in update-checks.json
    assert json.loads((local_home.root() / update_checks.STATE).read_text())["owlbear"]["success"]["latest"] == "v2"


@pytest.mark.parametrize("expected", [True, False], ids=["version-source", "unexpected"])
def test_a_failing_check_says_why_whole_on_the_page_and_in_the_log(expected, whole_error, monkeypatch):
    def broken(*_args) -> dict:
        if expected:
            raise versions.VersionError(whole_error)
        raise RuntimeError(whole_error)

    if expected:
        monkeypatch.setattr(versions, "target", broken)
        why = f"the versions could not be read: VersionError: {whole_error}"
    else:
        monkeypatch.setitem(CHECKS, "owlbear", broken)
        why = f"RuntimeError: {whole_error}"
    said: list[str] = []
    machine = SimpleNamespace(say=said.append, stopping=threading.Event(), updater=SimpleNamespace(thread=None))
    checks = Checks(machine, Clock(), lambda work: work())

    assert [s[1] for s in seen(checks, "owlbear", 2)] == ["", why]
    assert said == [f"update check of OwlBear failed: {why}"] * 2


def test_a_newer_version_stays_available_through_failures_until_withdrawn_or_applied(monkeypatch):
    """Commitment 15: the mark clears when the update is applied or no longer offered; a failed check says neither."""
    outcomes(monkeypatch, "owlbear", NEWER, REFUSED, REFUSED, UNREACHED, CURRENT)
    checks = Checks(stub(), Clock(), lambda work: work())
    assert [s[0::3] for s in seen(checks, "owlbear", 5)] == [
        ("newer", True), ("newer", True), ("failed", True), ("unknown", True), ("current", False),
    ]  # Sol F2  # fmt: skip

    outcomes(monkeypatch, "owlbear", NEWER, UNREACHED)
    seen(checks, "owlbear", 1)
    monkeypatch.setitem(update_checks.INSTALLED, "owlbear", lambda: "v2")  # applied, then a launch offline
    said = seen(checks, "owlbear", 1)[0]
    assert said == ("unknown", "", 1, False)  # Sol F3: never offers what is installed, never says current offline
    assert (shown(checks, "owlbear")["current"], checks.read()["available"]) == ("v2", 0)


def test_owlbear_leaves_the_available_total_while_its_own_update_runs_and_counts_again_once_it_ended(monkeypatch):
    """Its start is refused with "An update runs now" then; its entry stays, and work running counts as before."""
    outcomes(monkeypatch, "owlbear", NEWER)
    machine = stub()
    checks = Checks(machine, Clock(), lambda work: work())
    checks.start("owlbear")
    idle = checks.read()
    machine.busy = lambda: ["a running step"]
    assert (idle["available"], checks.read()["available"]) == (1, 1)

    ends = threading.Event()
    machine.updater.thread = threading.Thread(target=ends.wait)
    machine.updater.thread.start()
    try:
        assert machine.updater.unstartable() == "An update runs now"
        running = checks.read()
        assert (running["available"], running["updates"]) == (0, idle["updates"])  # its entry still newer, available
    finally:
        ends.set()
        machine.updater.thread.join()  # it ended failed or refused: OwlBear is still offered
    assert checks.read() == idle


@pytest.mark.usefixtures("intervals_unset")
def test_owlbear_is_checked_at_start_and_then_only_at_its_configured_interval(monkeypatch, shared_repo):
    shared = DataRepo(shared_repo[0])
    monkeypatch.setenv(data_repo.VIEW, str(shared.root))
    ran: list[str] = []
    monkeypatch.setitem(CHECKS, "owlbear", lambda: ran.append("owlbear") or FOUND)
    clock, machine = Clock(), stub()
    checks = Checks(machine, clock, lambda work: work())
    monkeypatch.setattr(machine.stopping, "wait", lambda _seconds: True)  # the loop's start only
    checks.loop()
    assert ran == ["owlbear"]
    assert shown(checks, "owlbear")["next_at"] == (clock.at + timedelta(hours=3)).isoformat()
    clock.passes(2)
    checks.tick()
    assert ran == ["owlbear"]
    clock.passes(1)
    checks.tick()
    assert ran == ["owlbear"] * 2

    hours(shared, owlbear=6)
    checks.tick()
    assert ran == ["owlbear"] * 2
    clock.passes(5)
    checks.tick()
    assert ran == ["owlbear"] * 2
    clock.passes(1)
    checks.tick()
    assert ran == ["owlbear"] * 3
    assert shown(checks, "owlbear")["next_at"] == (clock.at + timedelta(hours=6)).isoformat()

    def unreached() -> dict:
        ran.append("owlbear failed")
        raise UNREACHED

    monkeypatch.setitem(CHECKS, "owlbear", unreached)
    hours(shared, owlbear=24)
    clock.passes(24)
    checks.tick()
    clock.passes(1)  # after a failure: again within the hour, not the interval
    checks.tick()
    assert ran == ["owlbear"] * 3 + ["owlbear failed"] * 2


def test_the_owlbear_check_reports_an_unreadable_channel_before_fetch(monkeypatch, shared_repo):
    monkeypatch.setattr(machine_settings, "BASE", None)
    shared = DataRepo(shared_repo[0])
    shared.global_path.write_text("{bad json")
    monkeypatch.setattr(data_repo, "locate", lambda: shared)
    monkeypatch.setattr(versions, "fetch", lambda *_: pytest.fail("the channel must be read before fetching"))
    checks = Checks(stub(), Clock(), lambda work: work())
    for _ in range(2):
        checks.start("owlbear")
    said = shown(checks, "owlbear")
    assert (said["state"], "the global settings are unreadable: StoreError:" in said["reason"]) == ("failed", True)
    assert "JSONDecodeError" in said["reason"]


def homes(tmp_path, monkeypatch) -> tuple[Path, Path]:
    """Two homes, the first in use: the second stands for the one a test's teardown puts back (#804)."""
    a, b = tmp_path / "a" / ".owlbear", tmp_path / "b" / ".owlbear"
    for home in (a, b):
        home.mkdir(parents=True)
    move(monkeypatch, a)
    return a, b


def move(monkeypatch, home: Path) -> None:
    monkeypatch.setattr(local_home, "root", lambda: home)
    monkeypatch.setenv("HOME", str(home.parent))


def test_a_check_ending_after_its_home_moved_writes_only_in_the_home_its_host_started_with(tmp_path, monkeypatch):
    """#804: a worker still fetching when a test's teardown puts the real home back wrote into it when it ended."""
    a, b = homes(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def fetching(_channel=None):
        entered.set()
        release.wait(10)
        msg = "offline"
        raise versions.VersionError(msg)

    monkeypatch.setattr(versions, "target", fetching)
    checks = Checks(stub())  # its own worker threads, as the host's
    assert checks.start("owlbear")
    assert entered.wait(5)
    move(monkeypatch, b)  # the teardown
    release.set()
    assert checks.drain(10)
    assert [(home / update_checks.STATE).exists() for home in (b, a)] == [False, True]
    assert json.loads((a / update_checks.STATE).read_text())["owlbear"]["failures"] == 1


def test_the_hosts_stop_waits_a_while_for_its_checks_and_then_starts_none(tmp_path, monkeypatch):
    """#804: the stop waits up to DRAIN for the checks, says when one did not end, and starts no check after it."""
    _a, b = homes(tmp_path, monkeypatch)
    release, entered, ran = threading.Event(), threading.Event(), []

    def blocked(name: str) -> dict:
        ran.append(name)
        entered.set()
        release.wait(10)
        return FOUND

    for name in CHECKS:
        monkeypatch.setitem(CHECKS, name, lambda name=name: blocked(name))
    monkeypatch.setattr(update_checks, "DRAIN", 1.0)
    now = datetime.now(UTC)
    machine = Machine(HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=now, code=codebase.CURRENT))  # noqa: S106
    said: list[str] = []
    machine.say = said.append
    try:
        assert machine.checks.start("owlbear")
        assert entered.wait(5)
        assert not machine.checks.start("owlbear")  # being checked
        began = time.monotonic()
        machine.stop_all()
        took = time.monotonic() - began
        assert 0.9 <= took < 1.8, took
        assert any("the update checks did not end within 1 s" in line for line in said)
        assert not machine.checks.start("owlbear")  # stopping
        move(monkeypatch, b)
        release.set()
        assert machine.checks.drain(5)
        assert ran == ["owlbear"]
        assert not (b / update_checks.STATE).exists()
    finally:
        release.set()
        machine.checks.drain(10)


def test_a_check_slow_to_keep_its_record_still_ends_the_drain_within_its_time(monkeypatch):
    """The drain's limit includes waiting for the lock a check holds while it writes its record."""
    entered, release, said = threading.Event(), threading.Event(), []

    def slow(_path, _text):
        entered.set()
        release.wait(10)

    machine = stub()
    machine.say = said.append
    monkeypatch.setattr(update_checks, "atomic_write", slow)
    outcomes(monkeypatch, "owlbear", NEWER)
    checks = Checks(machine, Clock())
    try:
        assert checks.start("owlbear")
        assert entered.wait(5)
        began = time.monotonic()
        assert not checks.drain(0.2)
        assert time.monotonic() - began < 1
        assert said == ["the update checks did not end within 0 s"]
    finally:
        release.set()
        checks.drain(10)


def test_a_check_whose_record_cannot_be_written_still_ends_and_says_why(monkeypatch):
    def refused(path, _text):
        msg = f"read-only: {path}"
        raise OSError(msg)

    said: list[str] = []
    machine = stub()
    machine.say = said.append
    monkeypatch.setattr(update_checks, "atomic_write", refused)
    outcomes(monkeypatch, "owlbear", NEWER)
    checks = Checks(machine, Clock(), lambda work: work())
    assert checks.start("owlbear")
    assert (shown(checks, "owlbear")["state"], shown(checks, "owlbear")["checking"]) == ("newer", False)
    unkept = f"{checks.path} could not be written: OSError: read-only: {checks.path}"
    assert (said, checks.read()["unkept"]) == ([f"update checks: {unkept}"], unkept)


@pytest.fixture
def http():
    now = datetime.now(UTC)
    machine = Machine(HostRecord(url="http://127.0.0.1:9/", token="t", pid=1, started_at=now, code=codebase.CURRENT))  # noqa: S106
    machine.checks.spawn = lambda work: work()
    yield TestClient(app.create(machine), base_url="http://127.0.0.1", headers=AUTH)
    machine.stop_all()


@pytest.mark.usefixtures("intervals_unset")
def test_search_for_updates_runs_by_hand_with_the_recommended_interval(http, monkeypatch):
    def offline(_channel=None):
        message = "offline"
        raise versions.VersionError(message)

    monkeypatch.setattr(versions, "target", offline)
    assert [(u["name"], u["state"], u["hours"]) for u in http.get("/api/next/updates").json()["updates"]] == [
        ("owlbear", "unknown", 3),
    ]
    for _ in range(2):
        said = http.post("/api/next/updates/owlbear/check").json()
    [owlbear] = said["updates"]
    assert (owlbear["state"], owlbear["failures"], owlbear["reason"]) == (
        "failed",
        2,
        "the versions could not be read: VersionError: offline",
    )
    assert http.get("/api/next/updates").json() == said
    assert http.post("/api/next/updates/nothing/check").status_code == 404
