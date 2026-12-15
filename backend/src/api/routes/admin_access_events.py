"""System-admin read of the memory access events (#3165).

``GET /api/v1/admin/access-events``: the rows of ``memory_access_events`` of
every workspace (soft-deleted and purged ones included), newest first, behind
the system-admin gate in every ``SYSTEM_ADMIN_MODE`` (``AdminUser``; ``off`` is
404). No visibility condition applies: private contexts' rows are answered.

What a row answers is the service's (``services.memory_access_event_reader``):
``query_hash`` is never answered (``has_query``); the ids a refused caller
named (``requested_context_id``, ``requested_memory_id``) are answered here,
``requested_context_id`` never beside ``requested_memory_id``. Each read
writes one ``access_events_read`` audit row, committed before the answer.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.access_events import (
    CLIENT_ID_QUERY,
    CREDENTIAL_ID_QUERY,
    CURSOR_QUERY,
    LIMIT_QUERY,
    SESSION_REF_QUERY,
    SINCE_QUERY,
    UNTIL_QUERY,
    USER_ID_QUERY,
    WINDOW_DESCRIPTION,
    AccessEventPageResponse,
    AccessOperation,
    AccessOutcome,
    AccessPrincipalType,
    AccessSurface,
    page_response,
)
from api.routes.admin_audit_logs import ZonedDatetime
from auth.dependencies import AdminUser
from db.base import get_db
from services.memory_access_event_reader import (
    AccessEventFilters,
    Viewer,
    read_access_events,
    record_access_events_read,
)
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/access-events", tags=["admin"])


@router.get(
    "",
    response_model=AccessEventPageResponse,
    summary="Read the memory access events of every workspace",
    description=(
        "Who read, searched or changed which context and memory, in every workspace, "
        "newest first. Private contexts' rows are answered. `workspace_id` narrows to one "
        "workspace, a soft-deleted or purged one included. For a refused request, "
        "`metadata` answers the id the caller named (`requested_memory_id`, or "
        "`requested_context_id` when no memory was named). " + WINDOW_DESCRIPTION
    ),
)
async def list_access_events(
    admin: AdminUser,
    response: Response,
    db: AsyncSession = Depends(get_db),
    since: ZonedDatetime | None = SINCE_QUERY,
    until: ZonedDatetime | None = UNTIL_QUERY,
    limit: int = LIMIT_QUERY,
    cursor: str | None = CURSOR_QUERY,
    workspace_id: UUID | None = None,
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
    actor_id = str(admin["user_id"])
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
        viewer=Viewer(kind="system_admin", user_id=actor_id),
        filters=filters,
        cursor=cursor,
        limit=limit,
    )
    await record_access_events_read(
        db,
        actor_id=actor_id,
        actor_email=admin.get("email") or actor_id,
        resource="memory_access_events",
        page=page,
        limit=limit,
        cursor_set=cursor is not None,
    )
    logger.info(
        "access_events_listed",
        viewer_kind="system_admin",
        admin_user=actor_id,
        workspace_id=str(workspace_id) if workspace_id is not None else None,
        count=len(page.items),
        limit=limit,
        cursor_set=cursor is not None,
    )
    return page_response(page)
