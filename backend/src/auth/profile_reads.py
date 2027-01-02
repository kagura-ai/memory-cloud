"""Which workspace and context a read of a person's own data is confined to.

On an additional host profile the reads of ``auth.profile_route_scope``
(``PROFILE_READ_ROUTES``) answer one workspace: the live one of this account
and this profile, which the session dependency looks up on every request. It is
handed to the services the way the workspace of a workspace-scoped API key is:
a target of another workspace is not found. This comes on top of the rule of
the request's side (``services.workspace_side``). On the default profile the
value is the one of the key, as before.

Inside that workspace the reads answer one context, the one an MCP connection
of the profile works in (``services.profile_workspace.FixedContext``, #3435):
what the browser shows is what a connection reads and writes. Another context
of the workspace is not found either.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from services.memory_access_event_writer import emit_request_deny
from services.workspace_side import additional_profile
from utils.exceptions import NotFoundException


def read_workspace(user: Mapping[str, Any]) -> Any:
    """The workspace the read stays in; None for no confinement (default profile only).

    Args:
        user: The principal the request's auth dependency built.

    Raises:
        NotFoundException: On an additional profile the account has no live
            workspace. There is no other one to fall back to.
    """
    if additional_profile() is None:
        return user.get("api_key_workspace_id")
    workspace_id = user.get("current_workspace_id")
    if not isinstance(workspace_id, UUID):
        raise NotFoundException("Workspace")
    return workspace_id


async def fixed_context_id(
    db: AsyncSession, user: Mapping[str, Any], host_profile: str
) -> UUID | None:
    """The one context of the account on an additional profile; None while there is none.

    Raises:
        NotFoundException: The account has no live workspace there.
    """
    from services.profile_workspace import profile_fixed_context

    fixed = await profile_fixed_context(
        db, user["user_id"], read_workspace(user), host_profile=host_profile
    )
    return fixed.context_id


async def read_context(
    db: AsyncSession,
    user: Mapping[str, Any],
    named: UUID | None = None,
    *,
    operation: str | None = None,
) -> UUID | None:
    """The context the read answers.

    On the default profile ``named`` as it came, without a statement. On an
    additional profile the one context of its workspace, also when the request
    names none.

    Args:
        db: The session of the request.
        user: The principal the request's auth dependency built.
        named: The context the request names.
        operation: The name of the read in the access events; a refusal is
            recorded under it. None: the read records none.

    Raises:
        NotFoundException: On an additional profile: the account has no live
            workspace, its context is missing or unavailable, or ``named`` is
            another one. No other context is read instead.
    """
    profile = additional_profile()
    if profile is None:
        return named
    context_id = await fixed_context_id(db, user, profile)
    if context_id is None or (named is not None and named != context_id):
        if operation is not None and named is not None:
            await emit_request_deny(operation, user["user_id"], access="read", context_id=named)
        raise NotFoundException("Context", str(named) if named is not None else None)
    return context_id
