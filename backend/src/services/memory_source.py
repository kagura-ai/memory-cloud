"""The creation source of a memory (#3346): which client registration wrote it.

The source is one *client registration* in one *workspace*, read from what the
authentication adapters verified (``auth.history_principal``,
``auth.agent_scope``) and from nothing a request can say about itself:

- an OAuth access token: its ``client_id``, the same over token refreshes;
- an API key bound to an agent: the agent, whichever of its keys is used;
- any other API key: the key, carried to the replacement when it is rotated
  (:func:`carry_api_key_source`).

Everything else is unknown (NULL): a browser session names a user and not a
client, and the resource indexer, recoveries and maintenance have no client.

``memories.source_ref`` is set when the row is created and never after. It
describes a row and grants nothing: a filter on it is ANDed to the scope the
caller already has.

Memory reads return the stored reference and never join ``memory_sources``.
One read does: the lists of a person's connected apps show which reference
their own memories from each app carry (:func:`own_oauth_client_sources`).
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from sqlalchemy import ColumnElement, CursorResult, and_, delete, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from auth.agent_scope import get_agent_scope
from auth.history_principal import get_history_principal
from models.auth import APIKey, Context, OAuth2Client, WorkspaceMember
from models.memory import Memory
from models.memory_source import (
    SOURCE_KIND_AGENT,
    SOURCE_KIND_API_KEY,
    SOURCE_KIND_OAUTH_CLIENT,
    SUBJECT_MAX_LEN,
    MemorySource,
)
from utils.public_id import PublicIdPrefix, new_public_id, public_id_pattern

# How an unrecorded source reads, and the filter value that selects such rows.
SOURCE_REF_UNKNOWN = "unknown"
_SOURCE_REF = re.compile(public_id_pattern(PublicIdPrefix.MEMORY_SOURCE))
# The filter's grammar, for a FastAPI ``Query(pattern=...)``.
SOURCE_REF_FILTER_PATTERN = (
    f"^{SOURCE_REF_UNKNOWN}$|{public_id_pattern(PublicIdPrefix.MEMORY_SOURCE)}"
)


@dataclass(frozen=True)
class SourceIdentity:
    """A verified client registration: its kind and its server-side id."""

    kind: str
    subject: str


@dataclass(frozen=True)
class ClientSource:
    """The reference one client's memories carry in one workspace."""

    workspace_id: UUID
    source_ref: str


def current_source_identity() -> SourceIdentity | None:
    """The client registration this request authenticated as; None when unknown."""
    principal = get_history_principal()
    if principal.kind == "oauth":
        kind, subject = SOURCE_KIND_OAUTH_CLIENT, principal.client_id
    elif principal.kind == "api_key":
        agent = get_agent_scope()
        if agent is not None:
            kind, subject = SOURCE_KIND_AGENT, str(agent.agent_id)
        else:
            kind, subject = SOURCE_KIND_API_KEY, principal.credential_id
    else:
        return None
    if not subject or len(subject) > SUBJECT_MAX_LEN:
        return None
    return SourceIdentity(kind, subject)


async def resolve_source_ref(db: AsyncSession, workspace_id: UUID) -> str | None:
    """The ``source_ref`` of a memory this request creates in ``workspace_id``.

    The first write of a client in a workspace registers it, in the caller's
    transaction: a write that is rolled back registers nothing. For that reason
    the result is not kept from one memory to the next.

    Args:
        db: The session of the write.
        workspace_id: The workspace the memory is stored in.

    Returns:
        The source's public id, or None (unknown) without a verified client.
    """
    identity = current_source_identity()
    if identity is None:
        return None
    known = await db.scalar(
        select(MemorySource.public_id).filter_by(
            workspace_id=workspace_id, kind=identity.kind, subject=identity.subject
        )
    )
    if known is not None:
        return known
    # A concurrent first write of the same client waits here and gets the id the
    # other one committed: the no-op update makes RETURNING answer either way.
    insert = pg_insert(MemorySource).values(
        workspace_id=workspace_id,
        kind=identity.kind,
        subject=identity.subject,
        public_id=new_public_id(PublicIdPrefix.MEMORY_SOURCE),
    )
    return await db.scalar(
        insert.on_conflict_do_update(
            index_elements=["workspace_id", "kind", "subject"],
            set_={"subject": insert.excluded.subject},
        ).returning(MemorySource.public_id)
    )


async def own_oauth_client_sources(
    db: AsyncSession,
    *,
    user_id: str,
    client_ids: Collection[str],
    workspace_id: UUID | None = None,
) -> dict[str, list[ClientSource]]:
    """The references ``user_id``'s own memories from these OAuth clients carry (#3365).

    A source row belongs to a registration and a workspace, not to a person. It
    is returned only when the person is a member of the workspace and a memory
    of theirs, not in the trash and in a context they reach, carries it: what
    they can already read off their own memories. That somebody else used the
    client in a workspace is therefore not told.

    Args:
        db: The session to read in.
        user_id: The person whose memories count.
        client_ids: The ``client_id`` of each OAuth client to look up.
        workspace_id: The one workspace whose sources are returned; None is
            every workspace of the person.

    Returns:
        The sources by ``client_id``, oldest first. A client without one is absent.
    """
    if not client_ids:
        return {}
    # Local: the write path imports this module.
    from services.permission_service import reachable_memory_filter

    # Through the workspace's contexts, for the partial index on
    # (context_id, source_ref). Aliased: the reach predicate may select from
    # ``contexts`` itself.
    context = aliased(Context)
    carried = (
        select(Memory.id)
        .join(context, context.id == Memory.context_id)
        .where(
            context.workspace_id == MemorySource.workspace_id,
            Memory.source_ref == MemorySource.public_id,
            Memory.user_id == user_id,
            Memory.deleted_at.is_(None),
            await reachable_memory_filter(db, user_id),
        )
        .exists()
    )
    conditions = [
        MemorySource.kind == SOURCE_KIND_OAUTH_CLIENT,
        MemorySource.subject.in_(client_ids),
        carried,
    ]
    if workspace_id is not None:
        conditions.append(MemorySource.workspace_id == workspace_id)
    rows = await db.execute(
        select(MemorySource.subject, MemorySource.workspace_id, MemorySource.public_id)
        .join(
            WorkspaceMember,
            and_(
                WorkspaceMember.workspace_id == MemorySource.workspace_id,
                WorkspaceMember.user_id == user_id,
            ),
        )
        .where(*conditions)
        .order_by(MemorySource.created_at, MemorySource.workspace_id)
    )
    sources: dict[str, list[ClientSource]] = {}
    for client_id, in_workspace, public_id in rows:
        sources.setdefault(client_id, []).append(ClientSource(in_workspace, public_id))
    return sources


async def carry_api_key_source(db: AsyncSession, old_public_id: str, new_public_id: str) -> int:
    """Make the replacement of a rotated key the same source as the old key.

    In the rotation's own transaction. A rotation that did not call it would
    start a new source, never join another registration's. Agent-bound keys
    need none: their source is the agent.

    Returns:
        How many workspaces the key had a source in.
    """
    result = await db.execute(
        update(MemorySource)
        .where(MemorySource.kind == SOURCE_KIND_API_KEY, MemorySource.subject == old_public_id)
        .values(subject=new_public_id)
        .execution_options(synchronize_session=False)
    )
    return cast(CursorResult[Any], result).rowcount or 0


async def delete_orphaned_sources(db: AsyncSession) -> None:
    """Delete the sources whose API key or OAuth client no longer exists.

    An account erasure and a user deletion call it after they deleted the
    person's credentials, so no id of one stays behind, one deleted earlier
    included. The memories keep their ``source_ref``. Rows another such
    transaction holds are left to it.
    """
    orphaned = or_(
        and_(
            MemorySource.kind == SOURCE_KIND_API_KEY,
            ~select(APIKey.id).where(APIKey.public_id == MemorySource.subject).exists(),
        ),
        and_(
            MemorySource.kind == SOURCE_KIND_OAUTH_CLIENT,
            ~select(OAuth2Client.id).where(OAuth2Client.client_id == MemorySource.subject).exists(),
        ),
    )
    await db.execute(
        delete(MemorySource)
        .where(
            tuple_(MemorySource.workspace_id, MemorySource.kind, MemorySource.subject).in_(
                select(MemorySource.workspace_id, MemorySource.kind, MemorySource.subject)
                .where(orphaned)
                .with_for_update(skip_locked=True, of=MemorySource)
            )
        )
        .execution_options(synchronize_session=False)
    )


def parse_source_ref_filter(value: Any) -> str:
    """A ``source_ref`` filter value: one reference, or ``unknown``.

    Raises:
        ValueError: Anything else, a list included.
    """
    if isinstance(value, str) and (value == SOURCE_REF_UNKNOWN or _SOURCE_REF.fullmatch(value)):
        return value
    raise ValueError(f"source_ref must be the source_ref of a memory, or '{SOURCE_REF_UNKNOWN}'")


def source_ref_predicate(value: Any) -> ColumnElement[bool]:
    """The predicate on ``Memory`` of a ``source_ref`` filter, the same for every read.

    Raises:
        ValueError: See :func:`parse_source_ref_filter`.
    """
    ref = parse_source_ref_filter(value)
    if ref == SOURCE_REF_UNKNOWN:
        return Memory.source_ref.is_(None)
    return Memory.source_ref == ref


def public_source_ref(stored: str | None) -> str:
    """``source_ref`` as a reader sees it: an unrecorded one is said, not left out."""
    return stored or SOURCE_REF_UNKNOWN
