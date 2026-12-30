"""Context settings with a fixed value in a workspace of a host profile (#3394).

``FIXED_CONTEXT_SETTINGS`` is the only place that names a fixed setting and its
value: a writer passes every setting its request names, in one mapping, before
its first write or side effect, and one refused name refuses the whole request.
In a standard workspace nothing is fixed.

The requested value is compared with the fixed value, not with the stored one:
sending the fixed value again is allowed. A name that is absent is left
unchanged; a caller for which ``None`` means "not sent" leaves the name out.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import Context, Workspace
from services.workspace_kind import is_profile_row, is_profile_workspace_id
from utils.exceptions import FixedSettingError

FIXED_CONTEXT_SETTINGS: Final[Mapping[str, Any]] = MappingProxyType(
    {"is_public": False, "resource_id": None, "is_private": True}
)


def _keeps(value: Any, fixed: Any) -> bool:
    """``value`` leaves a setting at ``fixed``; an empty string names no value."""
    if fixed is None:
        return value is None or value == ""
    if isinstance(fixed, bool):
        return value is fixed
    return bool(value == fixed)


def fixed_violations(changes: Mapping[str, Any]) -> tuple[str, ...]:
    """Names of the table present in ``changes`` with a value other than the
    fixed one, in table order."""
    return tuple(
        name
        for name, fixed in FIXED_CONTEXT_SETTINGS.items()
        if name in changes and not _keeps(changes[name], fixed)
    )


async def assert_fixed_settings(
    db: AsyncSession, workspace: Workspace | UUID, changes: Mapping[str, Any]
) -> None:
    """Refuse ``changes`` that would set a fixed setting to another value.

    Without such a value nothing is read, whatever the workspace. Otherwise the
    kind comes from the loaded row, or from one read for an id.

    Raises:
        FixedSettingError: The workspace belongs to a host profile.
    """
    violations = fixed_violations(changes)
    if not violations:
        return
    if isinstance(workspace, UUID):
        profile = await is_profile_workspace_id(db, workspace)
    else:
        profile = is_profile_row(workspace)
    if profile:
        raise FixedSettingError(violations)


async def assert_fixed_context_settings(
    db: AsyncSession, context_id: UUID, changes: Mapping[str, Any]
) -> None:
    """``assert_fixed_settings`` for a caller that holds only a context id.

    A missing context passes: the caller's own not-found follows.

    Raises:
        FixedSettingError: The context's workspace belongs to a host profile.
    """
    if not fixed_violations(changes):
        return
    with db.no_autoflush:
        workspace_id = await db.scalar(select(Context.workspace_id).where(Context.id == context_id))
    if isinstance(workspace_id, UUID):
        await assert_fixed_settings(db, workspace_id, changes)
