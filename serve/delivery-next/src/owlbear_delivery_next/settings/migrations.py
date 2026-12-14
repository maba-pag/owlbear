"""Forward migrations for Change records and the role validator used by profile repair."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter

from owlbear_delivery_next.change_contracts.models import Role
from owlbear_delivery_next.change_contracts.profile_record import RoleModel

if TYPE_CHECKING:
    from collections.abc import Callable

type Migrations = dict[int, Callable[[dict[str, Any]], dict[str, Any]]]
ROLES: TypeAdapter[dict[Role, RoleModel]] = TypeAdapter(dict[Role, RoleModel])


def approval_receipts_dropped(data: dict[str, Any]) -> dict[str, Any]:
    """Change format 10 to 11: drop the receipts of decision files written at approval."""
    data.pop("decisions_published", None)
    return data


def decision_pin_dropped(data: dict[str, Any]) -> dict[str, Any]:
    """Change format 11 to 12: drop the approval-time copy of decisions and the note that it could not be read."""
    data.pop("decisions_baseline", None)
    data.pop("decisions_unpinned_at", None)
    return data
