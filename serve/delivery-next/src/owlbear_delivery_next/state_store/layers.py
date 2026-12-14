"""Settings layer storage and the format gate for settings, profiles and Change records."""

from __future__ import annotations

import contextlib
import json
import os
from typing import TYPE_CHECKING

from pydantic import ValidationError

from owlbear_delivery_next.change_contracts.models import Record
from owlbear_delivery_next.change_contracts.profile_record import Profile
from owlbear_delivery_next.git.command_failure import failure
from owlbear_delivery_next.local_system.storage_io import atomic_write, open_lock
from owlbear_delivery_next.settings import config as settings_config
from owlbear_delivery_next.settings.config import CONFIG_FORMAT, GlobalLayer, Layer, MachineLayer
from owlbear_delivery_next.state_store.database import FormatTooNewError, StoreError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from owlbear_delivery_next.settings.config import Settings
    from owlbear_delivery_next.settings.migrations import Migrations

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# These keys belong to parked sets and are ignored in files written by earlier versions.
PARKED_MACHINE_KEYS = (
    "update_check_hours_pds",
    "update_check_hours_impeccable",
    "retro_run_credit_limit",
    "replay_run_credit_limit",
    "retro_after_change",
    "retro_when_idle",
    "enrolled_chats",
)
_PARKED_KEYS = (
    "agents.repairer",
    "agents.test-reviewer",
    "agents.test-curator",
    "agents.updater",
    "agents.auditor",
    "agents.project-auditor",
    "agents.audit-verifier",
    "spotter",
    "agents.spotter",
    "agents.retro",
    "agents.retro-review",
    "guard_level",
    "memory.unremarkable_penalty",
    "memory.stale_factor",
    "memory.explore_slots",
    "memory.challenge_slots",
    "memory.recall_limit",
    *(f"machine.{key}" for key in PARKED_MACHINE_KEYS),
)


def parked(key: str) -> bool:
    """Whether a settings key as the Settings page names it (``agents.updater.model``) belongs to a parked set."""
    return any(key == name or key.startswith(f"{name}.") for name in _PARKED_KEYS)


def _validate[T: Record](model: type[T], data: dict) -> T:
    if issubclass(model, Layer):
        for key in (*_PARKED_KEYS, "prefs_imported", "roles_moved", "machine_moved"):
            section, dot, field = key.partition(".")
            if not dot:
                data.pop(section, None)
            elif isinstance(values := data.get(section), dict):
                values.pop(field, None)
    elif model is Profile:
        for key in ("prefs_import", "prefs_basis", "prefs_claim"):
            data.pop(key, None)
    return model.model_validate(data)


def _parse[T: Record](raw: str, name: str, model: type[T], current: int, forward: Migrations | None = None) -> T:
    try:
        data = json.loads(raw)
        version = data.get("format", 0)
    except (AttributeError, TypeError, ValueError) as exc:
        msg = f"state of {name} is unreadable: {failure(exc)}"
        raise StoreError(msg) from exc
    if type(version) is not int:  # int() would take 4.5 as 4, true as 1 and "4" as 4: a format is an integer only
        msg = f"state of {name} is unreadable"
        raise StoreError(msg)
    if version > current:
        msg = f"{name} has format {version}, newer than {current}"
        raise FormatTooNewError(msg)
    if version < current and (forward is None or version not in forward):
        recovery = (
            "OwlBear v2.56 is the last version that reads it"
            if forward is None and version > 0
            else "restore a versioned state file"
        )
        msg = f"state of {name} cannot be migrated to format {current}: unsupported format {version}; {recovery}"
        raise StoreError(msg)
    written = version
    try:
        while forward is not None and version < current:
            data = forward[version](data)
            version += 1
            data["format"] = version
        return _validate(model, data)
    except ValidationError as exc:
        if written < current:
            msg = f"state of {name} cannot be migrated to format {current}: {failure(exc)}"
        else:  # the current format with fields this Delivery does not know: a newer or different one wrote it
            msg = f"state of {name} was written by a newer or different Delivery ({_first(exc)}): {failure(exc)}"
        raise StoreError(msg) from exc
    except (KeyError, TypeError, ValueError) as exc:
        msg = f"state of {name} cannot be migrated to format {current}: {failure(exc)}"
        raise StoreError(msg) from exc


def _first(exc: ValidationError) -> str:
    error = exc.errors()[0]
    said = {"extra_forbidden": "unknown field", "missing": "missing field"}.get(error["type"], "invalid field")
    return f"{said} {'.'.join(map(str, error['loc']))}"


def layered(global_path: Path | None, config_path: Path | None, machine_path: Path) -> Settings:
    """The resolved settings: a project layer over this machine's over the global one; no code defaults (R15)."""
    glob = read_layer(global_path, GlobalLayer) if global_path else None
    project = read_layer(config_path, Layer) if config_path else Layer()
    try:
        return settings_config.resolve(glob, project, read_layer(machine_path, MachineLayer))
    except ValidationError as exc:  # each layer is valid, their combination is not (TD-209)
        msg = f"the settings do not combine: {failure(exc)}"
        raise StoreError(msg) from exc


def read_layer[T: Layer](path: Path, model: type[T]) -> T:
    """One settings layer under its format gate; an empty layer before the first save."""
    return read_layer_bytes(path, model)[0]


def read_layer_bytes[T: Layer](path: Path, model: type[T]) -> tuple[T, bytes]:
    """One settings layer and the exact bytes it was parsed from; an absent file is the empty layer."""
    try:
        raw = path.read_bytes()
        text = raw.decode()
    except FileNotFoundError:
        return model(), b""
    except (OSError, ValueError) as exc:  # ValueError: bytes that are not UTF-8
        msg = f"state of {path.stem} is unreadable: {failure(exc)}"
        raise StoreError(msg) from exc
    return _parse(text, path.stem, model, CONFIG_FORMAT), raw


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        fd = open_lock(dir_fd, blocking=True, name=f".{path.name}.lock")
    finally:
        os.close(dir_fd)
    try:
        yield
    finally:
        os.close(fd)


def read_layer_settled[T: Layer](path: Path, model: type[T]) -> T:
    """One layer under its lock: never a write whose *on_written* has not run yet."""
    with _locked(path):
        return read_layer(path, model)


def update_layer[T: Layer](
    path: Path, model: type[T], change: Callable[[T], T], on_written: Callable[[], None] | None = None
) -> T:
    """Read, change and write one layer under its own lock, so no concurrent save is lost; invalid writes nothing.

    *on_written* runs under the same lock right after the write, so nothing can land between the two.
    """
    with _locked(path):
        current = read_layer(path, model)
        new = model.model_validate(change(current).model_dump())
        atomic_write(path, new.model_dump_json(indent=1))
        if on_written:
            on_written()
        return new
