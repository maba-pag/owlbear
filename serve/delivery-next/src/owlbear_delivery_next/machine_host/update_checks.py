"""Update checks (D-01M63CCVRK8ZKFENY9F4A2K11A): whether OwlBear has a newer version.

OwlBear is checked when the host starts, on request, and at the effective interval. An unreadable interval
has no due time. A check only looks: it never installs, and runs regardless of automatic updates or activity.

``update-checks.json`` keeps, per update, its last success, last attempt, failures in a row and the last reason. A
failure shows only once two come in a row; until then the last success stands, except that offline is unknown, never
current. What is shown is read against the version installed now, so an update applied since is no longer offered;
a newer version stays available through failed checks until a check finds it withdrawn.

Idle-update and updater lookups publish their release observations here too, before announcing or
preparing a version. They do not change scheduled/manual check history or cadence. The page, menu and bundled-pack
banner all read this knowledge; a running update keeps its own selected target.
Successful lookups replace this knowledge under the same lock in completion order; display timestamps never
arbitrate freshness. A failed look retains the offer and supplies the pack's unknown-state diagnostic.

State polls reuse unchanged settings inputs; edits are seen on the next read. Each scheduler tick resolves again,
so a transient settings-read failure can recover without an edit.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from owlbear_delivery_next.git import command_failure
from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.local_system.storage_io import atomic_write
from owlbear_delivery_next.machine_host import impeccable, versions
from owlbear_delivery_next.state_store import machine_settings, registry

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from owlbear_delivery_next.machine_host.machine import Machine

STATE = "update-checks.json"  # in ~/.owlbear: each update's last success, attempt and failures; no history
TITLES = {"owlbear": "OwlBear"}
SHOWN = 2  # failures in a row before a failure shows
RETRY = timedelta(hours=1)  # after a failure, the next timed check comes this soon, unless the interval is shorter
TICK = 60.0  # seconds between the loop's looks whether a check is due
DRAIN = 5.0  # seconds the host's stop waits for the checks still running


class Failed(Exception):  # noqa: N818 - it names the outcome
    """A check that found nothing; ``offline`` when the source was not reached at all."""

    def __init__(self, detail: str, *, offline: bool = False) -> None:
        """Why, and whether the source was reached."""
        super().__init__(detail)
        self.offline = offline


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="seconds")


def _time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def owlbear() -> dict[str, Any]:
    """The version this machine would take, newer whether or not it pins another Impeccable; never installs.

    Its selected commit and pack travel together into the shared release record.

    Raises:
        versions.VersionError: The versions or their channel could not be read.
    """
    channel = versions.update_channel()
    choice = versions.target(channel)
    found, running = impeccable.found(choice, channel), versions.running()
    tag = str(found.get("version", ""))
    newer = bool(tag) and (versions.number(tag) or (0, 0)) > (versions.number(running) or (-1, -1))
    return {"newer": newer, "current": running, "latest": tag if newer else running,
            "detail": found["detail"], "channel": channel, "release": found}  # fmt: skip


CHECKS: dict[str, Callable[[], dict[str, Any]]] = {"owlbear": owlbear}
INSTALLED: dict[str, Callable[[], str]] = {
    "owlbear": versions.running,
}  # fmt: skip
ORDER: dict[str, Callable[[str], tuple[int, ...] | None]] = {
    "owlbear": versions.number,
}  # fmt: skip


def _installed(name: str) -> str:
    """The version of *name* installed now; empty when it cannot be read, so the last check's word stands."""
    try:
        return INSTALLED[name]()
    except Exception:  # noqa: BLE001 - a hint for the shown state; the check itself reads it again
        return ""


def _ahead(name: str, latest: str, current: str) -> bool:
    """Whether *latest* is still ahead of *current*; True when either cannot be ordered, as the check found."""
    a, b = ORDER[name](latest), ORDER[name](current)
    return a is None or b is None or a > b


class Checks:
    """The machine's update checks: at the start, at each interval, and by hand; what each found."""

    def __init__(
        self,
        machine: Machine,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        spawn: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        """What the last checks kept; nothing runs until ``loop`` or ``start``; without *spawn*, each has a thread."""
        self.machine, self.now, self.spawn, self.lock = machine, now, spawn, threading.Lock()
        self.checking: set[str] = set()
        self.workers: list[threading.Thread] = []  # the threads ``drain`` waits for
        self.path = local_home.root() / STATE  # a check ending after the home moved (a test's teardown) keeps it here
        self.unrestored = ""  # why the last checks' results could not be read at the start; said while the host runs
        self.unkept = ""  # why the last checks' results could not be written, until a write succeeds
        self.unsettled = ""  # why the machine settings could not be read at the last look
        self.unticked = ""  # why the last look whether a check is due failed, until one succeeds
        self.kept: dict[str, dict[str, Any]] = self._restored()
        self.settings: tuple[machine_settings.Inputs, dict[str, int | None], str | None] | None = None
        self.settings_lock = threading.Lock()
        self.settings_sources: tuple[Path, ...] = ()

    def _restored(self) -> dict[str, dict[str, Any]]:
        try:
            kept = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self.unrestored = f"{self.path} is unreadable, so they start afresh: {command_failure.failure(exc)}"
            self.machine.say(f"update checks: {self.unrestored}")
            return {}
        return {n: kept[n] for n in CHECKS if isinstance(kept, dict) and isinstance(kept.get(n), dict)}

    def _keep(self) -> None:
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write(self.path, json.dumps(self.kept, indent=2) + "\n")
        except OSError as exc:  # held until the host ends; the next check writes it again
            self.unkept = f"{self.path} could not be written: {command_failure.failure(exc)}"
            self.machine.say(f"update checks: {self.unkept}")
        else:
            self.unkept = ""

    def look(self) -> versions.Choice | None:
        """Discover and publish the host's next release, without changing scheduled/manual check timing."""
        if self.machine.stopping.is_set():
            msg = "OwlBear is stopping"
            raise versions.VersionError(msg)
        try:
            found = owlbear()
        except (versions.VersionError, registry.RegistryError) as exc:
            with self.lock:
                kept = self.kept.setdefault("owlbear", {})
                kept["release_failure"] = {
                    "at": _iso(self.now()),
                    "detail": f"the versions could not be read: {command_failure.failure(exc)}",
                }
                self._keep()
            raise
        with self.lock:
            kept = self.kept.setdefault("owlbear", {})
            kept["discovery"] = {"at": _iso(self.now()), **found}
            kept["release_failure"] = None
            self._keep()
        selected = found["release"]
        if selected["version"] or selected["notes"]:
            return versions.Choice(selected["version"], selected["commit"], tuple(selected["notes"]))
        return None

    def _known(self, name: str) -> dict[str, Any]:
        kept = self.kept.get(name, {})
        found = kept.get("discovery", kept.get("success"))
        return found if isinstance(found, dict) else {}

    def release(self) -> dict[str, Any]:
        """The bundled-pack banner, derived from the same observation as OwlBear's Newest."""
        with self.lock:
            known = self._known("owlbear")
            kept = known.get("release", {}) | {"checked_at": known.get("at")}
            if failed := self.kept.get("owlbear", {}).get("release_failure"):
                kept = {"detail": failed["detail"], "checked_at": failed["at"]}
        return impeccable.release(kept)

    def start(self, name: str) -> bool:
        """Check *name* now, unless it is being checked or the machine is stopping; whether a check started."""
        with self.lock:  # its thread starts under the lock, so a drain from now on waits for it
            if name in self.checking or self.machine.stopping.is_set():
                return False
            self.checking.add(name)
            if self.spawn is None:
                worker = threading.Thread(target=self._run, args=(name,), daemon=True, name="update-check")
                self.workers = [t for t in self.workers if t.is_alive()] + [worker]
                worker.start()
                return True
        self.spawn(lambda: self._run(name))
        return True

    def drain(self, timeout: float | None = None) -> bool:
        """Wait up to *timeout* (``DRAIN``) seconds for the checks running; whether all ended, said when not."""
        timeout = DRAIN if timeout is None else timeout
        deadline = time.monotonic() + timeout
        locked = self.lock.acquire(timeout=timeout)  # a check keeping its record holds it
        running = list(self.workers) if locked else []
        if locked:
            self.lock.release()
        for worker in running:
            worker.join(max(0.0, deadline - time.monotonic()))
        if not locked or any(worker.is_alive() for worker in running):
            self.machine.say(f"the update checks did not end within {timeout:.0f} s")
            return False
        return True

    def _run(self, name: str) -> None:
        at, found, failure = self.now(), None, None
        try:
            found = CHECKS[name]()
        except Failed as exc:
            failure = exc
        except (versions.VersionError, registry.RegistryError) as exc:
            failure = Failed(f"the versions could not be read: {command_failure.failure(exc)}")
        except Exception as exc:  # noqa: BLE001 - a check that broke is one more failure, never the loop's end
            failure = Failed(command_failure.failure(exc))
        with self.lock:
            kept = dict(self.kept.get(name, {}))
            kept["attempt_at"] = _iso(at)
            if failure is None:
                kept |= {"success": {"at": _iso(at), **found}, "failures": 0, "reason": "", "offline": False}
            else:
                kept |= {"failures": int(kept.get("failures", 0)) + 1, "reason": str(failure),
                         "offline": failure.offline}  # fmt: skip
            if name == "owlbear":
                kept["release_failure"] = {"at": _iso(self.now()), "detail": str(failure)} if failure else None
                if found is not None:
                    kept["discovery"] = {"at": _iso(self.now()), **found}
            self.kept[name] = kept
            self.checking.discard(name)
            self._keep()
        if failure is not None:
            self.machine.say(f"update check of {TITLES[name]} failed: {failure}")

    def _settings(self, *, refresh: bool = False) -> tuple[dict[str, int | None], str | None]:
        """Each interval and channel, reusing unchanged inputs; a tick also retries unchanged failures."""
        with self.settings_lock:
            inputs: machine_settings.Inputs = ()
            source_problem = ""
            try:
                inputs = machine_settings.update_check_inputs(self.settings_sources)
                if not refresh and (kept := self.settings) is not None and kept[0] == inputs:
                    return kept[1], kept[2]
                sources, source_problem = machine_settings.update_check_sources()
                if source_problem:
                    sources = tuple(dict.fromkeys((*self.settings_sources, *sources)))
                inputs = machine_settings.update_check_inputs(sources)
                self.settings_sources = sources
                resolved = machine_settings.current()
                hours = {n: getattr(resolved, f"update_check_hours_{n}") for n in CHECKS}
                channel = resolved.channel
            except Exception as exc:  # noqa: BLE001 - unreadable settings: no timed check; start and manual checks run
                reason = "\n".join(filter(None, (command_failure.failure(exc), source_problem)))
                if reason != self.unsettled:
                    self.machine.say(f"update checks: the machine settings could not be read: {reason}")
                self.unsettled = reason
                hours, channel = dict.fromkeys(CHECKS), None
            else:
                self.unsettled = "\n".join(filter(None, (resolved.notice, source_problem)))
            self.settings = inputs, hours, channel
            return hours, channel

    def _next(self, name: str, hours: int | None) -> datetime | None:
        """When the timed check of *name* is due; None when its interval cannot be read."""
        if hours is None:
            return None
        kept = self.kept.get(name, {})
        last = _time(kept.get("attempt_at"))
        if last is None:
            return self.now()
        wait = timedelta(hours=hours)
        return last + (min(wait, RETRY) if kept.get("failures") else wait)

    def tick(self) -> None:
        """Start each check whose interval has passed."""
        hours, now = self._settings(refresh=True)[0], self.now()
        for name in CHECKS:
            due = self._next(name, hours[name])
            if due is not None and due <= now:
                self.start(name)

    def loop(self) -> None:
        """Thread: every check at the start, then each at its interval, until the machine stops."""
        for name in CHECKS:
            self.start(name)
        while not self.machine.stopping.wait(TICK):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the loop outlives one failed look
                self.unticked = command_failure.failure(exc)
                self.machine.say(f"update checks failed: {self.unticked}")
            else:
                self.unticked = ""

    def read(self) -> dict[str, Any]:
        """Each update's state and when it is next checked; ``available`` counts each runnable newer one once.

        While OwlBear's own update runs, ``available`` leaves OwlBear out: its start is refused then. Its entry stays
        as it is, and other refusals (work running, the host stopping) do not change the count.

        ``unrestored`` says why the results kept before the host started were lost, if they were; ``unkept`` why the
        last results could not be written, ``unsettled`` why the machine settings could not be read and ``unticked``
        why the last look whether a check is due failed.
        """
        (hours, channel), installed = self._settings(), {n: _installed(n) for n in CHECKS}
        with self.lock:
            shown = [self._shown(n, hours[n], installed[n], channel) for n in CHECKS]
        thread = self.machine.updater.thread
        refused = "owlbear" if thread is not None and thread.is_alive() else None  # Start says "An update runs now"
        available = sum(1 for u in shown if u["available"] and u["name"] != refused)
        return {"updates": shown, "available": available, "unrestored": self.unrestored, "unkept": self.unkept,
                "unsettled": self.unsettled, "unticked": self.unticked}  # fmt: skip

    def _shown(self, name: str, hours: int | None, installed: str, channel: str | None) -> dict[str, Any]:
        kept = self.kept.get(name, {})
        success, failures = kept.get("success"), int(kept.get("failures", 0))
        found = self._known(name)
        # OwlBear's version to take depends on the channel: one found on another channel is unknown until checked again
        moved = name == "owlbear" and bool(found) and found.get("channel") != channel
        current, latest = installed or found.get("current", ""), found.get("latest", "")
        offered = not moved and bool(found.get("newer")) and _ahead(name, latest, current)  # applied: not offered
        if failures >= SHOWN:
            state = "unknown" if kept.get("offline") else "failed"
        elif offered:
            state = "newer"
        elif found and not moved and not (failures and kept.get("offline")):
            state = "current"
        else:
            state = "unknown"  # never checked, or not reached since: offline is never current
        due = self._next(name, hours)
        return {
            "name": name, "title": TITLES[name], "actionable": True, "state": state,
            "available": offered,  # until applied or found withdrawn, whatever a failure says
            "current": current, "latest": latest if offered else current,
            "detail": impeccable.MOVED if moved else found.get("detail", ""),
            "checked_at": success.get("at") if isinstance(success, dict) else None,
            "attempted_at": kept.get("attempt_at"), "failures": failures,
            "reason": kept.get("reason", "") if failures >= SHOWN else "", "checking": name in self.checking,
            "hours": hours, "next_at": _iso(due) if due else None,
        }  # fmt: skip
