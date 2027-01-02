"""What an MCP request on an additional host profile may reach (#3419).

The account has one workspace per additional host profile
(``services/profile_workspace.py``). A request on the endpoint of the profile
works in that workspace and in no other: ``mcp_server.transport`` asks here
once per request, after the credential was accepted and before an MCP session
is opened or looked up, and sets the answer as the workspace scope of the
request.

Nothing is created and nothing is kept: access that ends, or a workspace that
is deleted, counts at the next request.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from auth.session_grant import profile_access
from mcp_server.auth import get_mcp_profile_credential
from utils.exceptions import HostProfileAccessUnavailableError
from utils.logger import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from services.request_limits import RequestAllowance

logger = get_logger(__name__)


@dataclass(frozen=True)
class ProfileConnection:
    """The workspace of the request, the one context its calls work in, and the plan."""

    workspace_id: UUID
    #: None: there is no context to work in; ``context_unavailable`` says why.
    context_id: UUID | None
    #: None: the plan could not be read; the request is not limited (#3428).
    allowance: RequestAllowance | None = None
    #: The context is deleted or not the account's; False without a context: none was prepared yet (#3435).
    context_unavailable: bool = False


#: ``no_access``: the account may not use the profile. ``no_workspace``: it has
#: no live workspace there, or is not the owner member of it any more.
RefusalReason = Literal["no_access", "no_workspace"]


@dataclass(frozen=True)
class ProfileConnectionRefusal:
    """The request is refused; it never falls back to another workspace."""

    reason: RefusalReason


async def _plan_allowance(db: AsyncSession, workspace_id: UUID) -> RequestAllowance | None:
    """The plan whose request limit counts; None, with the session usable, when it is not read."""
    from services.request_limits import workspace_allowance

    try:
        return await workspace_allowance(db, workspace_id)
    except Exception as exc:  # noqa: BLE001 - a limit that cannot be read refuses nothing
        logger.error("mcp_profile_plan_unread", error=type(exc).__name__)
        await db.rollback()
        return None


async def resolve_profile_connection(
    user_id: str, *, host_profile: str
) -> ProfileConnection | ProfileConnectionRefusal:
    """The workspace, its one context and the plan of an accepted request.

    Four reads in one short session, which ends before the request goes on.

    Args:
        user_id: The account of the accepted credential.
        host_profile: The host profile of the request, not the default one.

    Returns:
        The connection, or why there is none. A request that carries no record
        of a credential of this profile is ``no_access``, without a read.

    Raises:
        HostProfileAccessUnavailableError: The access rows could not be read.
        Exception: Another read but the one of the plan failed. Never answered as a refusal: the
            caller answers 503.
    """
    credential = get_mcp_profile_credential()
    if credential is None or credential.host_profile != host_profile:
        logger.error("mcp_profile_connection_without_credential", profile=host_profile)
        return ProfileConnectionRefusal("no_access")

    from db.base import get_db
    from services.profile_workspace import owned_profile_workspace_id, profile_fixed_context

    async with contextlib.aclosing(get_db()) as sessions:
        async for db in sessions:
            outcome = await profile_access(user_id, host_profile=host_profile, db=db)
            if outcome == "unavailable":
                raise HostProfileAccessUnavailableError()
            if outcome != "allow":
                return ProfileConnectionRefusal("no_access")
            workspace_id = await owned_profile_workspace_id(db, user_id, host_profile=host_profile)
            if workspace_id is None:
                return ProfileConnectionRefusal("no_workspace")
            fixed = await profile_fixed_context(
                db, user_id, workspace_id, host_profile=host_profile
            )
            return ProfileConnection(
                workspace_id,
                fixed.context_id,
                await _plan_allowance(db, workspace_id),
                context_unavailable=fixed.unavailable,
            )
    raise RuntimeError("get_db yielded no session")  # pragma: no cover - it always yields
