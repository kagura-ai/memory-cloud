"""The kind of a workspace (#3378).

A workspace is of the standard kind (``workspaces.host_profile_id`` IS NULL) or
belongs to one host profile (``config/host_profiles.py``). One function writes
the column, ``services.profile_workspace.ensure_profile_workspace`` (#3384);
it runs only at a sign-in on an enabled profile (#3400). A profile is enabled
only outside production (``HOST_PROFILES_ALLOW_ENABLED``, ``config/settings.py``),
so every other deployment creates standard workspaces only.
The kind is read from the column alone, never from the
``HOST_PROFILES`` setting: a workspace keeps its kind when its profile leaves
the setting, and an empty setting does not skip the check. ``Workspace.kind``
is the same reading for a loaded row.

An operation of ``RESTRICTED_ACTIONS`` is refused in a workspace of a host
profile, whoever calls it (#3394). A function that holds the workspace row
calls ``refuse_on_profile_workspace``, which runs no statement; one that knows
the id only calls ``assert_standard_workspace``. Neither takes a lock: the kind
of a row never changes after creation.

``utils.plan_resolver`` imports this module, so it imports the model and the
errors and nothing else of the application.
"""

from __future__ import annotations

from typing import Any, Literal, get_args
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from models.auth import Workspace
from utils.exceptions import WorkspaceKindRestrictedError

RestrictedAction = Literal[
    "member_add",
    "invitation_create",
    "invitation_accept",
    "member_role_change",
    "ownership_transfer",
    "workspace_delete",
    "share_key_create",
    "resource_token_create",
    "connector_create",
    "agent_register",
    "feed_setup",
    "plan_change",
    "billing_entitlement_change",
    "addon_grant",
    "spend_cap_change",
    "integration_eligibility_change",
    "billing_handoff",
    "api_key_create",
]
RESTRICTED_ACTIONS: frozenset[str] = frozenset(get_args(RestrictedAction))


def is_standard(ws: Any = Workspace) -> ColumnElement[bool]:
    """SQL: ``ws`` (``Workspace`` or an alias of it) is of the standard kind."""
    return ws.host_profile_id.is_(None)


def is_profile_row(workspace: Workspace) -> bool:
    """The loaded row is a workspace of a host profile. No statement."""
    return isinstance(workspace.host_profile_id, str)


def refuse_on_profile_workspace(workspace: Workspace, *, action: RestrictedAction) -> None:
    """Refuse ``action`` on a loaded row of a host profile's workspace. No statement.

    Raises:
        WorkspaceKindRestrictedError: The row is a workspace of a host profile.
    """
    if is_profile_row(workspace):
        raise WorkspaceKindRestrictedError(action)


async def is_profile_workspace_id(db: AsyncSession, workspace_id: UUID) -> bool:
    """The kind of a workspace known by id only: one read, once per session and workspace.

    The read takes no lock, flushes nothing and loads no entity. A missing row
    reads as standard: the operation's own not-found follows.
    """
    # Memoised in a real dict only: a session stand-in without one is read every time.
    info = db.info
    cache = info.setdefault("workspace_kinds", {}) if isinstance(info, dict) else {}
    cached = cache.get(workspace_id)
    if isinstance(cached, bool):
        return cached
    with db.no_autoflush:
        value = await db.scalar(
            select(Workspace.host_profile_id).where(Workspace.id == workspace_id)
        )
    verdict = isinstance(value, str)
    cache[workspace_id] = verdict
    return verdict


async def assert_standard_workspace(
    db: AsyncSession, workspace_id: UUID, *, action: RestrictedAction
) -> None:
    """Refuse ``action`` for a workspace known by id only.

    Raises:
        WorkspaceKindRestrictedError: The id is a workspace of a host profile.
    """
    if await is_profile_workspace_id(db, workspace_id):
        raise WorkspaceKindRestrictedError(action)
