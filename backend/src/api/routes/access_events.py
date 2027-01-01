"""Read a workspace's memory access events (#3165).

``GET /api/v1/workspaces/{workspace_id}/access-events``: the rows of
``memory_access_events`` recorded in one workspace, newest first, for its
owners and admins. Session only (API keys are refused), no plan gate.

The service (``services.memory_access_event_reader``) decides which rows and
which values are answered: a private context's rows only to its creator (and
the accounts linked to the creator), no ``query_hash``, no session link
(``auth_session_ref``, ``session_id``, ``run_id``) and no requested ids of
refused requests. Each read writes one ``access_events_read`` audit row,
committed before the answer: a read whose row cannot be stored answers an
error and no rows.

The response models and query parameters here are shared with the
system-admin route (``api.routes.admin_access_events``).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.admin_audit_logs import ZonedDatetime
from auth.dependencies import SessionUser
from auth.workspace_roles import WorkspaceRole
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import Workspace, WorkspaceMember
from models.memory_access_event import (
    MAE_OPERATIONS,
    MAE_OUTCOMES,
    MAE_PRINCIPAL_TYPES,
    MAE_SURFACES,
)
from services.memory_access_event_reader import (
    CURSOR_MAX_CHARS,
    DEFAULT_LIMIT,
    MAX_LIMIT,
    AccessEventFilters,
    AccessEventPage,
    Viewer,
    read_access_events,
    record_access_events_read,
)
from services.permission_service import PermissionService
from services.workspace_side import in_scope_clause
from utils.exceptions import AuthorizationError, NotFoundException
from utils.logger import get_logger
from utils.query_bounds import NO_NUL_PATTERN

logger = get_logger(__name__)

router = APIRouter(tags=["workspaces"])

if TYPE_CHECKING:
    AccessOperation = str
    AccessOutcome = str
    AccessSurface = str
    AccessPrincipalType = str
else:
    # The MAE vocabularies: another value is a 422, and OpenAPI lists them.
    AccessOperation = Literal[MAE_OPERATIONS]
    AccessOutcome = Literal[MAE_OUTCOMES]
    AccessSurface = Literal[MAE_SURFACES]
    AccessPrincipalType = Literal[MAE_PRINCIPAL_TYPES]

# A keyed session ref is 32 lowercase hex characters (``auth.session_ref``).
SESSION_REF_PATTERN = r"^[0-9a-f]{32}$"


class AccessEventItem(TZAwareBaseModel):
    """One access event. ``query_hash`` is never answered (``has_query``), nor
    ``auth_session_ref``, ``session_id`` or ``run_id``, as in the audit export."""

    model_config = ConfigDict(extra="forbid")

    id: int
    occurred_at: datetime
    workspace_id: UUID
    context_id: UUID | None
    memory_id: UUID | None
    user_id: str
    principal_type: str
    credential_id: str | None
    client_id: str | None
    api_key_prefix: str | None
    agent_id: UUID | None
    trace_id: str | None
    surface: str
    operation: str
    outcome: str
    policy_decision: str | None
    result_count: int | None
    latency_ms: int | None
    has_query: bool
    metadata: dict[str, Any] | None


class AccessEventPageResponse(TZAwareBaseModel):
    """A page, newest first; ``since`` / ``until`` are the window it was read in."""

    model_config = ConfigDict(extra="forbid")

    items: list[AccessEventItem]
    next_cursor: str | None
    since: datetime
    until: datetime


def page_response(page: AccessEventPage) -> AccessEventPageResponse:
    """The response of a page read by the service."""
    return AccessEventPageResponse(
        items=[AccessEventItem(**item) for item in page.items],
        next_cursor=page.next_cursor,
        since=page.since,
        until=page.until,
    )


# Shared parameter declarations (the admin route uses the same).
SINCE_QUERY = Query(
    None,
    description=(
        "Rows at or after this time, ISO 8601 with a zone. Default: `until` minus 7 days."
    ),
)
UNTIL_QUERY = Query(None, description="Rows before this time, ISO 8601 with a zone. Default: now.")
LIMIT_QUERY = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
CURSOR_QUERY = Query(
    None,
    max_length=CURSOR_MAX_CHARS,
    description="`next_cursor` of the previous page, with the same filters and window.",
)
USER_ID_QUERY = Query(None, min_length=1, max_length=255, pattern=NO_NUL_PATTERN)
CREDENTIAL_ID_QUERY = Query(None, min_length=1, max_length=64, pattern=NO_NUL_PATTERN)
CLIENT_ID_QUERY = Query(None, min_length=1, max_length=48, pattern=NO_NUL_PATTERN)
SESSION_REF_QUERY = Query(None, pattern=SESSION_REF_PATTERN)

WINDOW_DESCRIPTION = (
    "The window is `[since, until)`, at most 31 days; `since` defaults to `until` minus "
    "7 days and `until` to now. A time without a zone is a 422. A page that takes longer "
    "than 5 seconds answers 503 `access_events_query_timeout`: ask for a narrower window "
    "or more filters. `query_hash` is never answered; `has_query` says whether the row "
    "holds one. `auth_session_ref`, `session_id` and `run_id` are not answered (as in "
    "the audit export); `auth_session_ref` is still a filter. Each read stores one `access_events_read` audit row with the filters "
    "used (the `user_id` filter as a keyed hash, the credential, client and session "
    "filters only as given or not), committed before the answer."
)


async def _admin_of_deleted_workspace(db: AsyncSession, user_id: str, workspace_id: UUID) -> bool:
    """Whether the caller is an owner or admin of this soft-deleted workspace."""
    found = await db.scalar(
        select(WorkspaceMember.id)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.role.in_([WorkspaceRole.OWNER, WorkspaceRole.ADMIN]),
            Workspace.deleted_at.isnot(None),
            *in_scope_clause(),
        )
    )
    return found is not None


@router.get(
    "/workspaces/{workspace_id}/access-events",
    response_model=AccessEventPageResponse,
    summary="Read the workspace's memory access events",
    description=(
        "Who read, searched or changed which context and memory in this workspace, newest "
        "first. Owners and admins of the workspace, browser session only. A private "
        "context's rows are answered only to its creator (and the accounts linked to the "
        "creator); rows of a purged context only when they were recorded as shared. "
        "Refused requests are answered without the ids the caller named. " + WINDOW_DESCRIPTION
    ),
)
async def get_workspace_access_events(
    workspace_id: UUID,
    user: SessionUser,
    response: Response,
    db: AsyncSession = Depends(get_db),
    since: ZonedDatetime | None = SINCE_QUERY,
    until: ZonedDatetime | None = UNTIL_QUERY,
    limit: int = LIMIT_QUERY,
    cursor: str | None = CURSOR_QUERY,
    user_id: str | None = USER_ID_QUERY,
    context_id: UUID | None = None,
    memory_id: UUID | None = None,
    credential_id: str | None = CREDENTIAL_ID_QUERY,
    client_id: str | None = CLIENT_ID_QUERY,
    auth_session_ref: str | None = SESSION_REF_QUERY,
    agent_id: UUID | None = None,
    principal_type: AccessPrincipalType | None = None,
    operation: AccessOperation | None = None,
    outcome: AccessOutcome | None = None,
    surface: AccessSurface | None = None,
) -> AccessEventPageResponse:
    response.headers["Cache-Control"] = "no-store"
    reader_id = str(user["user_id"])
    try:
        await PermissionService(db).check_workspace_admin(reader_id, workspace_id)
    except AuthorizationError:
        # A soft-deleted workspace is a 404 to its own owners and admins;
        # everyone else gets the uniform 403 (no existence oracle).
        if await _admin_of_deleted_workspace(db, reader_id, workspace_id):
            raise NotFoundException("Workspace") from None
        raise
    filters = AccessEventFilters(
        since=since,
        until=until,
        workspace_id=workspace_id,
        user_id=user_id,
        context_id=context_id,
        memory_id=memory_id,
        credential_id=credential_id,
        client_id=client_id,
        auth_session_ref=auth_session_ref,
        agent_id=agent_id,
        principal_type=principal_type,
        operation=operation,
        outcome=outcome,
        surface=surface,
    )
    page = await read_access_events(
        db,
        viewer=Viewer(kind="workspace_admin", user_id=reader_id, workspace_id=workspace_id),
        filters=filters,
        cursor=cursor,
        limit=limit,
    )
    await record_access_events_read(
        db,
        actor_id=reader_id,
        actor_email=user.get("email") or reader_id,
        resource=f"workspace:{workspace_id}",
        page=page,
        limit=limit,
        cursor_set=cursor is not None,
    )
    logger.info(
        "access_events_listed",
        viewer_kind="workspace_admin",
        reader=reader_id,
        workspace_id=str(workspace_id),
        count=len(page.items),
        limit=limit,
        cursor_set=cursor is not None,
    )
    return page_response(page)
