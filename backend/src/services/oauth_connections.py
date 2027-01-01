"""The OAuth connections of an account on an additional host profile (#3414).

A connection is one approval of a client: the tokens that share a grant id. The
default host profile lists applications instead
(``services.credential_default_context.list_grants``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Uuid, and_, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from auth.host_profile import stored_profile
from models.auth import OAuth2Client, OAuth2Token
from services.credential_default_context import client_sources_or_none, usable_token
from services.memory_source import ClientSource
from services.operation_history import decode_cursor, encode_cursor
from utils.exceptions import CursorInvalidError, ValidationError


@dataclass(frozen=True)
class ConnectionSummary:
    """One connection that still works."""

    grant_id: UUID
    client_name: str
    scopes: list[str]
    first_issued_at: datetime
    last_issued_at: datetime
    sources: list[ClientSource] = field(default_factory=list)
    sources_available: bool = True


@dataclass(frozen=True)
class ConnectionPage:
    """A page of connections; ``next_cursor`` is None on the last one."""

    connections: list[ConnectionSummary]
    next_cursor: str | None


def _position(cursor: str) -> tuple[datetime, UUID]:
    """The last issue time (naive UTC, as the column) and the grant id a cursor names."""
    try:
        at, grant_id = decode_cursor(cursor)
    except ValidationError:
        raise CursorInvalidError() from None
    return at.replace(tzinfo=None), grant_id


async def list_connections(
    db: AsyncSession,
    *,
    user_id: str,
    host_profile: str,
    workspace_id: UUID | None,
    limit: int,
    cursor: str | None = None,
) -> ConnectionPage:
    """The connections of the account on the profile that still work, newest issue first.

    A connection is listed while it has a token that is not revoked and has an
    unexpired access token or a usable refresh token. ``scopes`` are those of
    such tokens. The two times are taken over every token of the connection,
    also the ones a refresh replaced, so ``first_issued_at`` stays the time of
    the first token.

    The client is found by its id alone: a client that belongs to another
    profile by now keeps the connections it was given here.

    A page starts after the position of ``cursor``: the last issue time, then
    the grant id. A connection that is refreshed between two pages moves to the
    front of the list and is not on a later page.

    ``sources`` are those of ``workspace_id`` alone, the workspace of the
    profile, and none without one. A source belongs to a client registration
    and a workspace, so two connections of one client have the same.

    Args:
        db: The session to read in.
        user_id: The account.
        host_profile: The id of an additional host profile.
        workspace_id: The account's workspace on the profile; None while it has none.
        limit: The most connections of a page.
        cursor: ``next_cursor`` of the page before.

    Raises:
        ValueError: ``host_profile`` is the default profile.
        CursorInvalidError: ``cursor`` is not one of this list (400).
    """
    stored = stored_profile(host_profile)
    if stored is None:
        raise ValueError("Connections are listed on an additional host profile")
    last_issued_at = func.max(OAuth2Token.issued_at)
    live = and_(OAuth2Token.revoked.is_(False), usable_token())
    having = [func.bool_or(live)]
    if cursor is not None:
        at, after = _position(cursor)
        having.append(
            tuple_(last_issued_at, OAuth2Token.grant_id)
            < tuple_(literal(at, DateTime), literal(after, Uuid))
        )
    rows = (
        await db.execute(
            select(
                OAuth2Token.grant_id,
                OAuth2Token.client_id,
                OAuth2Client.client_name,
                func.min(OAuth2Token.issued_at),
                last_issued_at,
                func.array_agg(func.distinct(OAuth2Token.scope)).filter(live),
            )
            .join(OAuth2Client, OAuth2Client.client_id == OAuth2Token.client_id)
            .where(
                OAuth2Token.user_id == user_id,
                OAuth2Token.host_profile.is_not_distinct_from(stored),
                OAuth2Token.grant_id.is_not(None),
            )
            .group_by(OAuth2Token.grant_id, OAuth2Token.client_id, OAuth2Client.client_name)
            .having(and_(*having))
            .order_by(last_issued_at.desc(), OAuth2Token.grant_id.desc())
            .limit(limit + 1)
        )
    ).all()
    page = rows[:limit]
    sources: dict[str, list[ClientSource]] | None = {}
    if page and workspace_id is not None:
        sources = await client_sources_or_none(
            db, user_id, {row.client_id for row in page}, workspace_id=workspace_id
        )
    connections = [
        ConnectionSummary(
            grant_id=grant_id,
            client_name=client_name,
            scopes=sorted({scope for value in scopes or [] if value for scope in value.split()}),
            first_issued_at=first,
            last_issued_at=last,
            sources=sources.get(client_id, []) if sources is not None else [],
            sources_available=sources is not None,
        )
        for grant_id, client_id, client_name, first, last, scopes in page
    ]
    next_cursor = None
    if len(rows) > limit:
        next_cursor = encode_cursor(connections[-1].last_issued_at, connections[-1].grant_id)
    return ConnectionPage(connections, next_cursor)
