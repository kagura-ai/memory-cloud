"""The caller's OAuth connections on an additional host profile (#3414).

A connection is one approval of an app on the profile, with every token issued
from it. Two approvals of one app are two connections.

- ``GET /me/oauth/connections``: those that still work, newest issue first.
- ``DELETE /me/oauth/connections/{grant_id}``: end one. Its pending
  authorization code is deleted and its tokens are revoked; the rows stay.

Both exist on an additional host profile only: on the default one, which lists
applications (``me_oauth_grants.py``), they answer as an unknown path does
(router-level dependency). They are registered while ``HOST_PROFILES`` lists an
entry. Session only, and only the caller's own connections on the profile of
the request: any other id answers the same 404 as one that does not exist.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Query, Request, status
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.me_oauth_grants import OAuthGrantSource
from auth.dependencies import SessionUser
from auth.host_profile import request_profile_id
from auth.profile_surfaces import require_additional_profile
from config.settings import Settings
from db.base import get_db
from models.api_base import TZAwareBaseModel
from services.oauth_connections import list_connections
from services.oauth_grant_revocation import revoke_grant
from utils import get_user_id
from utils.exceptions import NotFoundException
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/me/oauth/connections",
    tags=["me-oauth"],
    dependencies=[Depends(require_additional_profile)],
)


class OAuthConnection(TZAwareBaseModel):
    """One approval of an app by the caller."""

    grant_id: UUID = Field(..., description="The id of the connection, the same after a refresh")
    client_name: str = Field(..., description="The client's registered name")
    scopes: list[str] = Field(..., description="Scopes of the connection's usable tokens")
    first_issued_at: datetime = Field(
        ..., description="When the first token of the connection was issued"
    )
    last_issued_at: datetime = Field(
        ...,
        description=(
            "When the newest token of the connection was issued. Not the time of the "
            "client's last request"
        ),
    )
    sources: list[OAuthGrantSource] = Field(
        ...,
        description=(
            "The `source_ref` that memories of the caller from this client carry in the "
            "workspace of the host profile; empty before the client's first write for the "
            "caller. A source belongs to the client registration, not to one connection: two "
            "connections of one client show the same"
        ),
    )
    sources_available: bool = Field(
        ...,
        description=(
            "`false` when the sources could not be read for this answer: `sources` is then "
            "empty and does not mean that the client wrote nothing. `true` otherwise"
        ),
    )


class OAuthConnectionPage(TZAwareBaseModel):
    """A page of the caller's connections."""

    connections: list[OAuthConnection] = Field(..., description="Newest issue first")
    next_cursor: str | None = Field(
        ..., description="Send it as `cursor` for the next page; null on the last page"
    )


@router.get("", response_model=OAuthConnectionPage)
async def list_oauth_connections(
    user: SessionUser,
    request: Request,
    limit: int = Query(50, ge=1, le=100, description="The most connections of a page"),
    cursor: str | None = Query(
        None, max_length=512, description="`next_cursor` of the page before; omit for the first"
    ),
    db: AsyncSession = Depends(get_db),
) -> OAuthConnectionPage:
    """List the caller's connections on this host profile, newest issue first.

    A connection that is refreshed between two pages moves to the front of the
    list and is not on a later page.

    Raises:
        CursorInvalidError: ``cursor`` is not one of this list (400).
    """
    page = await list_connections(
        db,
        user_id=get_user_id(user),
        host_profile=request_profile_id(request),
        # On an additional profile the session names the account's workspace there.
        workspace_id=user["current_workspace_id"],
        limit=limit,
        cursor=cursor,
    )
    return OAuthConnectionPage(
        connections=[
            OAuthConnection(
                grant_id=connection.grant_id,
                client_name=connection.client_name,
                scopes=connection.scopes,
                first_issued_at=connection.first_issued_at,
                last_issued_at=connection.last_issued_at,
                sources=[
                    OAuthGrantSource(workspace_id=s.workspace_id, source_ref=s.source_ref)
                    for s in connection.sources
                ],
                sources_available=connection.sources_available,
            )
            for connection in page.connections
        ],
        next_cursor=page.next_cursor,
    )


@router.delete("/{grant_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def end_oauth_connection(
    grant_id: UUID,
    user: SessionUser,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> None:
    """End one connection of the caller on this host profile.

    Its pending authorization code is deleted and its access and refresh tokens
    are revoked at once. The caller's other connections, also those of the same
    app, go on.

    Raises:
        NotFoundException: The caller has no such connection on this host
            profile, or it was already ended (404).
    """
    user_id = get_user_id(user)
    host_profile = request_profile_id(request)
    tokens = await revoke_grant(db, user_id, host_profile=host_profile, grant_id=grant_id)
    if not tokens:
        # One body for every id that names nothing here; the transaction is rolled back.
        raise NotFoundException("OAuth connection")
    await db.commit()
    logger.info(
        "oauth_connection_ended",
        user_id=user_id,
        host_profile=host_profile,
        grant_id=str(grant_id),
        tokens=tokens,
    )


def register_profile_oauth_connection_routes(app: FastAPI, settings: Settings) -> bool:
    """Include the two routes while ``HOST_PROFILES`` lists an entry; False and nothing added otherwise."""
    if not settings.host_profile_list:
        return False
    app.include_router(router, prefix="/api/v1")
    return True
