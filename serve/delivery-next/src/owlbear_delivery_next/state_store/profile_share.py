"""The confirmed project profile: kept in the project's shared folder, re-checked once in each clone (TD-147).

Without a shared repository it stays in the clone's store. A clone's own profile moves to the shared folder once; the
old file stays as the recovery copy. A clone that found its profile in the shared folder detects its facts once at its
first host start, so confirmations that still hold carry over. Push permission, hooks and install facts stay in this
clone's overlay; another clone's shared copy of those facts never counts.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.profile_record import PROFILE_FORMAT, Profile
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.github.provider import ProviderError
from owlbear_delivery_next.impeccable.detector import DetectorError
from owlbear_delivery_next.local_system.data_repo import DataRepoError
from owlbear_delivery_next.local_system.storage_io import atomic_write, open_lock
from owlbear_delivery_next.settings import migrations, profile
from owlbear_delivery_next.state_store import github_writer, profile_authority
from owlbear_delivery_next.state_store.database import StoreError
from owlbear_delivery_next.state_store.layers import _parse
from owlbear_delivery_next.state_store.profile_authority import config_digest
from owlbear_delivery_next.state_store.profile_errors import (
    Basis,
    SourceChangedError,
    TargetChangedError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.profile_record import ProfileEntry
    from owlbear_delivery_next.local_system.data_repo import DataRepo
    from owlbear_delivery_next.state_store.store import Store

PROFILE = "profile.json"
LOCAL = "profile.local.json"
DETECTED = "profile.detected"  # a new marker forces the old unbound observations to be checked once
ROLES_MOVED = "roles-moved"  # the staged repair marks the old profile as handled
_log = logging.getLogger(__name__)
ABSENT = profile_authority.ABSENT


class ProfileUnreadError(StoreError):
    """A read that does not wait met a save in the shared data folder and may answer nothing kept."""


_polled: dict[Path, Profile | StoreError | None] = {}  # per store: the last outcome of a read that does not wait


def path(store: Store) -> Path:
    """Where the project's profile is: in its shared folder, else in the clone's store."""
    return store.shared.root / store.name / PROFILE if store.shared else store.root / PROFILE


def write(
    store: Store,
    prof: Profile,
    *,
    replace_unreadable: bool = False,
    basis: Basis | None = None,
    previous: Profile | None = None,
) -> str:
    """Write the profile; in the shared folder also commit and push it: what the owner should know, else nothing.

    An ordinary save refuses an unreadable saved profile; only the explicit repair (*replace_unreadable*) replaces
    it, and only while the old profile and the shared profile still have the digests in *basis* (under the lock).
    """
    with _writer(store):
        if basis and basis.owned:
            basis.owned()  # a newer or missing replacement is refused before anything is pulled or written
        current = _current_for_write(store, replace_unreadable=replace_unreadable)
        authority = any(
            entry and (entry.ci_consent or entry.ci_named)
            for profiled in (prof, current, previous)
            if profiled is not None
            for entry in (profiled.entries.get(profile.DECLARED),)
        )
        if basis is None and previous == prof and _read_unlocked(store) == prof:
            notice = _publish(store, store.shared, prof, f"settings: {store.name}: project profile")
            if authority:
                profile_authority.sync(store, notice)
            return notice
        # the target is judged against the remote's current bytes, not a stale clone; a failed sync says nothing of them
        if basis or authority:
            profile_authority.sync(store)
        if basis and basis.source and config_digest(store.root / PROFILE) != basis.source:
            msg = "The old profile changed while you answered; nothing was saved. Run setup again to review it."
            raise SourceChangedError(msg)
        if basis and basis.target and config_digest(path(store)) != basis.target:
            msg = "The shared profile changed while you answered; nothing was saved. Run setup again to review it."
            raise TargetChangedError(msg)
        try:
            current = _current_for_write(store, replace_unreadable=replace_unreadable)
            prof = prof if replace_unreadable else profile_authority.keep(prof, current, previous)
            _keep_local(store, prof)
            return _publish(store, store.shared, prof, f"settings: {store.name}: project profile")
        finally:
            if basis and basis.rebind and store.shared:
                basis.rebind(config_digest(path(store)))


@contextlib.contextmanager
def _writer(store: Store, *, create: bool = True, shared: bool = True) -> Iterator[None]:
    if store.shared and shared:
        with store.shared.locked():
            yield
        return
    if create:
        store.root.mkdir(parents=True, exist_ok=True)
    directory = os.open(store.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = open_lock(directory, blocking=True, name=".profile.lock")
    finally:
        os.close(directory)
    try:
        yield
    finally:
        os.close(fd)


def read(store: Store) -> Profile | None:
    """Read both profile halves under their writer lock; absence alone returns None."""
    if not _present(path(store)):
        return None
    try:
        with _writer(store, create=False):
            return _read_unlocked(store)
    except FileNotFoundError:
        return None
    except (DataRepoError, OSError, ValueError) as exc:
        msg = f"the profile could not be read: {failure(exc)}"
        raise StoreError(msg) from exc


def polled(store: Store, *, kept: bool = True) -> Profile | None:
    """The profile for a caller that must not wait for a save in the shared data folder, such as a page's poll.

    With a shared repository it reads under the readers' hold of the repository-wide lock, which never waits and
    which a save excludes. While a save holds the lock it answers the store's last outcome, an error included.
    It raises `ProfileUnreadError` when a save runs and no outcome is kept yet, or the caller takes no *kept* one:
    a write must rest on a profile read for it.
    """
    if not store.shared:
        return store.read_profile()
    try:
        with store.shared.quiet() as free:
            if free:
                _polled[store.root] = _read_unlocked(store)
    except StoreError as exc:
        _polled[store.root] = exc
    except (OSError, ValueError) as exc:  # a `DataRepoError` is a `ValueError`
        _polled[store.root] = StoreError(f"the profile could not be read: {failure(exc)}")
    else:
        if not free and (not kept or store.root not in _polled):
            msg = "the profile is not read now: a save into the shared data folder is running"
            raise ProfileUnreadError(msg)
    if isinstance(outcome := _polled[store.root], StoreError):
        raise outcome.with_traceback(None)
    return outcome


def _read_unlocked(store: Store) -> Profile | None:
    """The coherent reader for a caller already holding the profile's writer lock, or the readers' hold of it."""
    source = path(store)
    return merged(store, _read(source)) if _present(source) else None


def _current_for_write(store: Store, *, replace_unreadable: bool) -> Profile | None:
    """Read the saved profile; only an explicit repair treats an unreadable profile as absent."""
    try:
        return _read_unlocked(store)
    except StoreError:
        if not replace_unreadable:
            raise
        return None


def _present(source: Path) -> bool:
    try:
        source.stat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        msg = f"the profile is unreadable: {source}: {failure(exc)}"
        raise StoreError(msg) from exc
    return True


def merged(store: Store, prof: Profile) -> Profile:
    """Only this clone's own local source or overlay supplies its detected capabilities."""
    base = profile.shared_entries(prof.entries) if store.shared else prof.entries
    return prof.model_copy(update={"entries": {**base, **_local(store)}})


def _shared_part(prof: Profile) -> Profile:
    return prof.model_copy(update={"entries": profile.shared_entries(prof.entries)})


def _local_part(prof: Profile) -> dict[str, ProfileEntry]:
    return {key: entry for key, entry in prof.entries.items() if profile.local_key(key)}


def _keep_local(store: Store, prof: Profile) -> None:
    local = _local_part(prof)
    store.root.mkdir(parents=True, exist_ok=True)
    overlay = store.root / LOCAL
    if local:
        atomic_write(overlay, Profile(entries=local).model_dump_json(indent=1))
    else:
        overlay.unlink(missing_ok=True)


def _read(source: Path) -> Profile:
    from owlbear_delivery_next.state_store.store import _load  # noqa: PLC0415 - the store imports this module

    return _load(source, Profile, PROFILE_FORMAT, migrations.PROFILE)


def _local(store: Store) -> dict[str, ProfileEntry]:
    overlay = store.root / LOCAL
    try:
        fd = os.open(overlay, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        msg = f"this clone's profile facts are unreadable: {overlay}: {failure(exc)}"
        raise StoreError(msg) from exc
    try:
        with os.fdopen(fd, encoding="utf-8") as source:
            local = _parse(source.read(), "profile.local", Profile, PROFILE_FORMAT, migrations.PROFILE)
    except (OSError, UnicodeError) as exc:
        msg = f"this clone's profile facts are unreadable: {overlay}: {failure(exc)}"
        raise StoreError(msg) from exc
    if any(not profile.local_key(key) for key in local.entries):
        msg = "the clone's profile overlay contains non-local facts"
        raise StoreError(msg)
    return local.entries


def _stage(store: Store, prof: Profile) -> Path:
    prof = _parse(prof.model_dump_json(), "profile", Profile, PROFILE_FORMAT, migrations.PROFILE)
    target = path(store)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, _shared_part(prof).model_dump_json(indent=1))
    return target


def _publish(store: Store, shared: DataRepo | None, prof: Profile, message: str) -> str:
    target = _stage(store, prof)
    return shared.publish(target, message) if shared else ""


def adopt(store: Store) -> None:
    """Move the clone's own profile to the project's shared folder once; the old file stays."""
    local = store.root / PROFILE
    if not store.shared or not local.exists() or path(store).exists():
        return
    with store.shared.locked():
        if path(store).exists():  # another clone moved its profile while this one waited
            return
        try:
            own = _read(local)
        except StoreError as exc:
            _log.warning("Could not adopt the clone profile %s: %s", local, failure(exc))
            return
        own = own.model_copy(update={"entries": {**own.entries, **_local(store)}})
        _keep_local(store, own)
        _publish(store, store.shared, own, f"settings: {store.name}: project profile moved from its clone")
        local.replace(local.with_name(f"{PROFILE}.moved"))


def checked(store: Store, repo: Path) -> Profile | None:
    """Observe shared or unbound legacy facts once in this clone; only a saved success gets its marker."""
    prof, mark, shared = store.read_profile(), store.root / DETECTED, store.shared
    if prof is None or mark.exists():
        return prof
    if shared is None and not profile.unbound(prof):
        return prof
    try:
        fresh = profile.detect(repo, profile.provider(prof, repo, github_writer.of(store, repo, detecting=True)), prof)
    except (DetectorError, ProviderError) as exc:
        msg = f"the project profile could not be detected: {failure(exc)}"
        raise StoreError(msg) from exc
    try:
        kept = _replaced(store, prof, fresh)
        if kept is None:
            return store.read_profile()  # a changed snapshot must be reconciled before detection is acknowledged
        fresh = kept
    except DataRepoError as exc:
        msg = f"the detected profile could not be published: {failure(exc)}"
        raise StoreError(msg) from exc
    atomic_write(mark, f"profile v{fresh.version} detected in this clone\n")
    return fresh


def _replaced(store: Store, old: Profile, new: Profile) -> Profile | None:
    """Keep concurrent local intent; publish fresh shared facts only against the snapshot they observed."""
    with _writer(store):
        current = _read_unlocked(store)
        before, now = _local_part(old), _local_part(current) if current is not None else _local(store)
        found = _local_part(new)
        local: dict[str, ProfileEntry] = {}
        for key in sorted(before.keys() | now.keys() | found.keys()):
            entry = now.get(key) if now.get(key) != before.get(key) else found.get(key)
            if entry is not None:
                local[key] = entry
        kept = new.model_copy(update={"entries": {**profile.shared_entries(new.entries), **local}})
        _keep_local(store, kept)
        if current is None or _shared_part(current) != _shared_part(old):
            return None
        notice = _publish(store, store.shared, kept, f"settings: {store.name}: project profile detected in a clone")
        if notice:
            msg = f"the detected profile could not be published: {notice}"
            raise StoreError(msg)
    return None if now != before else kept
