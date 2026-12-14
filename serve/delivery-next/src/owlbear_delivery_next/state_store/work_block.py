"""Settings read failures that prevent work from starting."""

from __future__ import annotations

from typing import TYPE_CHECKING

from owlbear_delivery_next.local_system import local_home
from owlbear_delivery_next.state_store import machine_settings, registry
from owlbear_delivery_next.state_store.database import StoreError
from owlbear_delivery_next.state_store.layers import layered
from owlbear_delivery_next.state_store.store import MACHINE_SETTINGS

if TYPE_CHECKING:
    from owlbear_delivery_next.local_system.data_repo import DataRepo
    from owlbear_delivery_next.settings.config import Settings
    from owlbear_delivery_next.state_store.store import Store

UNREADABLE = "settings can't be read: "


def text(reason: str) -> str:
    """Display a standalone refusal, or nothing after a successful read."""
    return f"{UNREADABLE}{reason}" if reason else ""


def outside(shared: DataRepo | None) -> Settings:
    """Resolve machine preferences over Global and the recommendations, outside any project."""
    return layered(shared.global_path if shared else None, None, local_home.root() / MACHINE_SETTINGS)


def machine() -> str:
    """Why machine settings cannot be read, if anything."""
    try:
        resolved = machine_settings.current()
    except registry.RegistryError as exc:
        return str(exc)
    return "" if resolved.notice == machine_settings.NO_SHARED else resolved.notice


def of_store(store: Store, here: str | None = None) -> str:
    """The project and machine settings read failures, if any."""
    own = ""
    try:
        store.settings()
    except StoreError as exc:
        own = str(exc)
    return "; ".join(filter(None, (own, machine() if here is None else here)))


def of_folder(shared: DataRepo, folder: str, here: str | None = None) -> str:
    """Read failures of the folder's settings and the machine, without requiring registration."""
    own = ""
    try:
        layered(shared.global_path, shared.project_path(folder), local_home.root() / MACHINE_SETTINGS)
    except StoreError as exc:
        own = str(exc)
    return "; ".join(filter(None, (own, machine() if here is None else here)))
