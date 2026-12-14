"""Inspect and retire the old clone profile during staged repair."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from owlbear_delivery_next.change_contracts.profile_record import PROFILE_FORMAT, Profile
from owlbear_delivery_next.local_system.storage_io import atomic_write
from owlbear_delivery_next.settings import migrations
from owlbear_delivery_next.state_store.profile_share import ABSENT, PROFILE, ROLES_MOVED

if TYPE_CHECKING:
    from pathlib import Path

    from owlbear_delivery_next.change_contracts.models import Role
    from owlbear_delivery_next.change_contracts.profile_record import RoleModel
    from owlbear_delivery_next.state_store.store import RoleSourceError, Store


def roles_of(data: bytes, old: Path) -> dict[Role, RoleModel]:
    """The role overrides of the old profile's *data*, judged as the move judges them (see ``_old_roles``)."""
    from owlbear_delivery_next.state_store.store import (  # noqa: PLC0415 - the store imports this module
        RoleSourceError,
        StoreError,
        _parse,
    )

    try:
        raw = data.decode()
        content = json.loads(raw)
        version = _format_of(content)
    except (TypeError, ValueError) as exc:  # a UnicodeDecodeError is a ValueError too
        raise _unreadable(old, exc) from exc
    roles: dict[Role, RoleModel] = {}
    if version == 1:
        try:
            roles = migrations.ROLES.validate_python(content.get("roles", {}))
        except ValueError as exc:  # pydantic's ValidationError is a ValueError
            msg = f"the old profile's role overrides are invalid: {exc}; repair {old}, then reopen"
            raise RoleSourceError(msg) from exc
    try:
        _parse(raw, PROFILE, Profile, PROFILE_FORMAT, migrations.PROFILE)  # the whole profile must be this build's
    except StoreError as exc:
        raise RoleSourceError(str(exc)) from exc
    return roles


def snapshot(old: Path) -> tuple[str, RoleSourceError | None]:
    """The digest of the old profile's bytes now, and why its role overrides cannot be read from those same bytes.

    ``ABSENT`` with no reason when the file is gone; the caller judges any other ``None`` reason as readable.
    """
    from owlbear_delivery_next.state_store.store import RoleSourceError  # noqa: PLC0415 - the store imports this module

    try:
        data = old.read_bytes()
    except FileNotFoundError:
        return ABSENT, None
    except OSError as exc:
        return "", _unreadable(old, exc)
    try:
        roles_of(data, old)
    except RoleSourceError as exc:
        return hashlib.sha256(data).hexdigest(), exc
    return hashlib.sha256(data).hexdigest(), None


def _unreadable(old: Path, exc: Exception) -> RoleSourceError:
    from owlbear_delivery_next.state_store.store import RoleSourceError  # noqa: PLC0415 - the store imports this module

    msg = f"the old profile could not be read to move its role overrides: {exc}; repair or replace {old}, then reopen"
    return RoleSourceError(msg)


def retire_source(store: Store) -> None:
    """Mark an uninspectable old profile as handled once an owner's confirmed replacement is published.

    Its role overrides were discarded by that confirmation, so later opens do not inspect it again. The file stays.
    """
    text = "the old profile was replaced by a confirmed profile; its roles were not moved\n"
    atomic_write(store.root / ROLES_MOVED, text)


def _format_of(data: object) -> int:
    """The profile's format: a whole number as an int or a digit string; a bool, float or other type is refused."""
    if not isinstance(data, dict):
        msg = "not a profile object"
        raise TypeError(msg)
    fmt = data.get("format", 0)
    if isinstance(fmt, bool) or not isinstance(fmt, int | str):
        msg = f"format {fmt!r} is not a whole number"
        raise TypeError(msg)
    return int(fmt)  # a string such as "1.5" raises ValueError here
