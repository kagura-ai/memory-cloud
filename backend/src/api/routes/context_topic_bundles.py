"""The topic bundles Sleep built in a context (#3245, experimental job 3).

``GET /api/v1/contexts/{context_id}/topic-bundles`` lists the bundles whose
seed memory the caller (or an account linked to it) wrote, rendered from the
live rows as a recall shows them, each with ``current`` (whether a recall may
serve it now), its similarity threshold and the Sleep report that wrote it.

A bundle shows memory text, so the route needs the person's own credential:
an agent-bound, delegated or connector key is refused
(``sleep_jobs_policy.require_own_credential``, 403 ``AUTH-101``), and so is a
capacity-locked workspace (``CAPACITY-001``). Reading takes access to the
context. Bundles are listed whether or not the switch is on now.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import APIKeyOrSessionUser
from db.base import get_db
from models.schemas import TopicBundleItem
from services.permission_service import CapacityPolicy, PermissionService
from services.sleep_jobs_policy import require_own_credential
from services.topic_bundles import TOPIC_BUNDLE_LIST_MAX, list_bundles
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/contexts", tags=["context-topic-bundles"])


class TopicBundleListItem(BaseModel):
    """One topic bundle of the caller's in a context."""

    bundle_id: str
    type: str = Field(description="Always 'topic_bundle'")
    derived: bool = Field(description="Always true: built by Sleep, not a memory")
    form: str = Field(description="'timeline'")
    built_at: str | None = Field(default=None, description="When Sleep last wrote it (UTC)")
    current: bool = Field(
        description="Whether a recall may serve it now (false once a member changed; "
        "the next Sleep pass repairs it)"
    )
    similarity_threshold: float = Field(description="The cosine threshold its members passed")
    report_id: str | None = Field(default=None, description="The Sleep report that wrote it")
    member_count: int = Field(description="Members when it was written, the seed included")
    total_items: int = Field(
        description="Members listed: those still live in the context and written by the "
        "seed's author (a forgotten, erased or moved member is not listed)"
    )
    items: list[TopicBundleItem] = Field(
        description="Every listed member, oldest first, with no character cap"
    )


class TopicBundleListResponse(BaseModel):
    """A page of the caller's topic bundles in a context."""

    context_id: UUID
    bundles: list[TopicBundleListItem]
    next_cursor: str | None = Field(
        default=None, description="Pass as cursor for the next page; null on the last"
    )


@router.get("/{context_id}/topic-bundles", response_model=TopicBundleListResponse)
async def list_topic_bundles(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
    limit: int = Query(20, ge=1, le=TOPIC_BUNDLE_LIST_MAX),
    cursor: UUID | None = Query(None, description="next_cursor of the previous page"),
) -> Any:
    """List the topic bundles Sleep built from the caller's memories in a context.

    Experimental (``sleep_topic_bundles``, off by default). Bundles whose seed
    the caller or a linked account wrote, by id; each rendered from the live
    rows with ``current``.

    Raises:
        403 ``AUTH-101`` (``own_credential_required``) for an agent-bound,
        delegated or connector credential; 404 for a context the caller cannot
        open; 403 ``CAPACITY-001`` on a capacity-locked workspace.
    """
    require_own_credential()
    user_id = user["user_id"]
    context, _role = await PermissionService(db).check_context_access(
        user_id,
        context_id,
        capacity=CapacityPolicy.BLOCKED,
        key_workspace_id=user.get("api_key_workspace_id"),
    )
    from services.search_service import own_author_ids

    authors = await own_author_ids(
        db, user_id, workspace_id=context.workspace_id, context_ids=[context_id]
    )
    try:
        bundles, after = await list_bundles(
            db, authors=authors, context_id=context_id, limit=limit, after=cursor
        )
    except Exception as e:
        logger.error(
            "topic_bundles_list_failed",
            context_id=str(context_id),
            error_class=type(e).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list topic bundles",
        ) from e
    return TopicBundleListResponse(
        context_id=context_id,
        bundles=[TopicBundleListItem.model_validate(b) for b in bundles],
        next_cursor=str(after) if after else None,
    )
