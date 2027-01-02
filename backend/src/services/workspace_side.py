"""The workspaces a request reaches: those of its host profile (#3423).

A request of the default profile reaches standard workspaces only, a request
of an additional profile the workspaces of that profile only
(``services.workspace_kind``). Whether the account belongs to the workspace is
asked elsewhere and stays a separate question: a caller refuses a workspace out
of scope with the answer it gives to an account that is no member.

The side is the profile id of the request, set around it by the session
middleware wrapper (``api/main.py``) and by the MCP endpoint
(``mcp_server/transport.py``). Code outside a request (workers, CLI, erasure)
has no side, and then there is no rule.

A loaded row is always judged from its column. A workspace known by id only,
and a list query, are judged on the default side only while ``HOST_PROFILES``
lists an entry, enabled or not: without one no statement and no condition is
added. Keep the entry listed, with ``enabled: false``, as long as workspaces of
it exist.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from auth.host_profile import configured_profiles
from config.host_profiles import DEFAULT_PROFILE_ID
from models.auth import Workspace
from services.workspace_kind import is_profile_row, is_profile_workspace_id, is_standard

#: The profile id of the current request; None: no request, no rule.
_request_side: ContextVar[str | None] = ContextVar("workspace_request_side", default=None)


@contextmanager
def request_side(profile_id: str | None) -> Iterator[None]:
    """Run the block as a request of ``profile_id``; the value before is restored.

    ``None`` runs it without a side: a part of a request that acts for no
    member, as an administrator's view of an account or an internal service.
    """
    token = _request_side.set(profile_id)
    try:
        yield
    finally:
        _request_side.reset(token)


def additional_profile() -> str | None:
    """The additional host profile the request belongs to.

    None on the default profile and outside a request.
    """
    side = _request_side.get()
    return None if side == DEFAULT_PROFILE_ID else side


def _listed() -> bool:
    return bool(configured_profiles())


def row_in_scope(workspace: Workspace) -> bool:
    """Whether the request reaches the loaded workspace. No statement."""
    side = _request_side.get()
    if side is None:
        return True
    if side == DEFAULT_PROFILE_ID:
        return not is_profile_row(workspace)
    return workspace.host_profile_id == side


async def id_in_scope(db: AsyncSession, workspace_id: UUID) -> bool:
    """Whether the request reaches a workspace known by id only.

    At most one read per session and workspace. A missing row is in scope on
    the default side, where the caller's own not-found follows, and out of
    scope on an additional profile. A failed read raises.
    """
    side = _request_side.get()
    if side is None:
        return True
    if side == DEFAULT_PROFILE_ID:
        return not _listed() or not await is_profile_workspace_id(db, workspace_id)
    # Memoised in a real dict only, as the kind is.
    info = db.info
    cache = info.setdefault("workspace_side", {}) if isinstance(info, dict) else {}
    cached = cache.get((side, workspace_id))
    if isinstance(cached, bool):
        return cached
    with db.no_autoflush:
        found = await db.scalar(
            select(Workspace.id).where(Workspace.id == workspace_id, *in_scope_clause())
        )
    cache[(side, workspace_id)] = found is not None
    return found is not None


def in_scope_clause(ws: Any = Workspace) -> list[ColumnElement[bool]]:
    """SQL: the conditions that keep the workspaces the request reaches, or none.

    Args:
        ws: ``Workspace`` or an alias of it, as the statement reads it.
    """
    side = _request_side.get()
    if side is None:
        return []
    if side == DEFAULT_PROFILE_ID:
        return [is_standard(ws)] if _listed() else []
    return [ws.host_profile_id == side]


def key_workspace_clause(ws: Any = Workspace) -> list[ColumnElement[bool]]:
    """SQL: the condition on the workspace a stored credential names, or none.

    An API key and an observation credential work in standard workspaces only,
    whoever asks; the side of the request plays no part. Nothing is added
    while ``HOST_PROFILES`` is empty.

    Args:
        ws: ``Workspace`` or an alias of it, as the statement reads it.
    """
    return [is_standard(ws)] if _listed() else []
