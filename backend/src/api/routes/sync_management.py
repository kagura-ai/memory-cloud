"""Explicit human control of a retained workspace-owned synchronization target."""

from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from api.routes.sync_feeds import (
    Database,
    body_names_key,
    bounded_body,
    exact_query,
    json_body,
    optional_bounded_body,
)
from api.routes.sync_installations import SYNC_RESPONSES, Manager, Reader, SyncControlRoute
from config.settings import get_settings
from models.sync_feed_schemas import BASE_LIMITS, MAX_RECORDS, Hash, StrictBody
from models.sync_mode_access_schemas import SyncModeAccess
from models.sync_resume_receipt_schemas import SyncResumeReceiptCommand, SyncResumeReceiptView
from services.sync_contract import retained_resume_served
from services.sync_management import control_mode, management_enabled, read_mode_access
from services.sync_resume import confirm_resume, reconnect, resume_diff, resume_preview
from services.sync_resume_receipt import read_resume_receipt
from utils.exceptions import SyncProtocolError

# The longest diff: every live row retired, every record published, one item per feed.
MAX_DIFF_OFFSET = 2 * MAX_RECORDS + BASE_LIMITS["feeds"]

router = APIRouter(
    prefix="/workspaces/{workspace_id}/sync-installations/{installation_id}/management",
    tags=["workspace-sync"],
    route_class=SyncControlRoute,
    dependencies=[Depends(management_enabled)],
    responses=SYNC_RESPONSES,
)


class ModeCommand(StrictBody):
    """One immutable logical control operation."""

    operation_id: UUID


class ModeExpectation(StrictBody):
    """Exact public management snapshot confirmed by the requesting human."""

    mode: Literal["feed", "stopping", "manual"]
    epoch: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
    generation: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
    stop_event_id: Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]


class GuardedModeCommand(ModeCommand):
    """An optional atomic precondition; only omission retains legacy semantics."""

    # SkipJsonSchema describes the accepted optional object, not the omission sentinel.
    expected: ModeExpectation | SkipJsonSchema[None] = Field(default_factory=lambda: None)

    @model_validator(mode="before")
    @classmethod
    def explicit_null_is_not_omission(cls, value: Any) -> Any:
        """A requested guard that is null must never silently become a legacy control."""
        if isinstance(value, dict) and "expected" in value and value["expected"] is None:
            raise ValueError("invalid_mode_precondition")
        return value


class ResumePreviewCommand(StrictBody):
    """The feeds to leave out of the resume; omission resumes every feed (#3357)."""

    # SkipJsonSchema describes the accepted optional list, not the omission sentinel.
    retained_feed_ids: (
        Annotated[
            list[UUID],
            Field(
                min_length=1,
                max_length=BASE_LIMITS["feeds"],
                json_schema_extra={"uniqueItems": True},
            ),
        ]
        | SkipJsonSchema[None]
    ) = Field(default_factory=lambda: None)

    @model_validator(mode="before")
    @classmethod
    def explicit_null_is_not_omission(cls, value: Any) -> Any:
        """A list that is null must never silently become a full resume."""
        if (
            isinstance(value, dict)
            and "retained_feed_ids" in value
            and value["retained_feed_ids"] is None
        ):
            raise ValueError("invalid_retained_feeds")
        return value

    @model_validator(mode="after")
    def each_feed_once(self) -> Self:
        """Two spellings of one UUID are the same feed."""
        ids = self.retained_feed_ids
        if ids is not None and len(set(ids)) != len(ids):
            raise ValueError("invalid_retained_feeds")
        return self


class ResumeCommand(ModeCommand):
    """Consent names the exact expiring preview, never arbitrary records or targets."""

    preview_id: UUID
    diff_hash: Hash


class ReconnectCommand(ModeCommand):
    """Fresh current-owner consent for the same retained installation."""

    authorization_id: UUID


@router.post(
    "/resume/receipt",
    response_model=SyncResumeReceiptView,
    openapi_extra=json_body(SyncResumeReceiptCommand),
)
async def inspect_sync_resume_receipt(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Manager, db: Database
) -> SyncResumeReceiptView:
    """Read an original outcome as current Editor, without replaying confirmation."""
    exact_query(request)
    body, _ = await bounded_body(request, SyncResumeReceiptCommand)
    return await read_resume_receipt(db, workspace_id, installation_id, principal, body)


@router.post("/reconnect", openapi_extra=json_body(ReconnectCommand))
async def reconnect_sync_management(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Manager, db: Database
) -> dict:
    """Reauthorize a retained target; leave content in manual mode until explicit resume."""
    exact_query(request)
    body, _ = await bounded_body(request, ReconnectCommand)
    return await reconnect(
        db, workspace_id, installation_id, principal, body.operation_id, body.authorization_id
    )


@router.get("/access", response_model=SyncModeAccess)
async def management_access(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Reader, db: Database
) -> SyncModeAccess:
    """Inspect capacity-safe lifecycle capabilities with ordinary human login."""
    exact_query(request)
    return await read_mode_access(db, workspace_id, installation_id, principal)


@router.get("")
async def management_status(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Reader, db: Database
) -> dict:
    """Inspect mode after normal workspace/context authorization, even after expiry."""
    exact_query(request)
    return await control_mode(db, workspace_id, installation_id, principal)


@router.post("/stop", openapi_extra=json_body(GuardedModeCommand))
async def stop_sync_management(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Manager, db: Database
) -> dict:
    """Fence new work atomically; retain the editing lock until drain completes."""
    exact_query(request)
    body, _ = await bounded_body(request, GuardedModeCommand)
    return await control_mode(
        db,
        workspace_id,
        installation_id,
        principal,
        body.operation_id,
        expected=body.expected.model_dump(mode="json") if body.expected is not None else None,
    )


@router.post("/finalize", openapi_extra=json_body(GuardedModeCommand))
async def finalize_sync_management(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Manager, db: Database
) -> dict:
    """Unlock only with exclusive writer exclusion and successful canonical indexing."""
    exact_query(request)
    body, _ = await bounded_body(request, GuardedModeCommand)
    return await control_mode(
        db,
        workspace_id,
        installation_id,
        principal,
        body.operation_id,
        finalize=True,
        expected=body.expected.model_dump(mode="json") if body.expected is not None else None,
    )


@router.post("/resume/preview", openapi_extra=json_body(ResumePreviewCommand, required=False))
async def preview_sync_resume(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Manager, db: Database
) -> dict:
    """Obtain finite consent for strict source candidates versus current manual data.

    Every configured feed needs a fresh candidate. The optional body names feeds
    to leave out instead (`retained_feed_ids`; served while
    `sync.resume.retained.v1` is advertised, otherwise 400): their unchanged rows
    stay as they are, and their edited or deleted rows are published again from
    the last committed records. The answer then also carries the `restore` and
    `retained` totals and `retained_feed_ids`. An unknown feed, or a list naming
    every feed, is refused with 409.
    """
    exact_query(request)
    retained = None
    if retained_resume_served(get_settings()):
        body = await optional_bounded_body(request, ResumePreviewCommand)
        retained = body.retained_feed_ids if body is not None else None
    elif await body_names_key(request, "retained_feed_ids"):
        # Any other body stays ignored, as before the field existed.
        raise SyncProtocolError("invalid_request")
    return await resume_preview(
        db, workspace_id, installation_id, principal, retained_feed_ids=retained or ()
    )


@router.get("/resume/diff")
async def read_sync_resume_diff(
    workspace_id: UUID,
    installation_id: UUID,
    request: Request,
    principal: Manager,
    db: Database,
    preview_id: UUID,
    offset: Annotated[int, Query(ge=0, le=MAX_DIFF_OFFSET)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict:
    """Page only the exact human's still-current resume snapshot."""
    exact_query(request, {"preview_id", "offset", "limit"})
    return await resume_diff(
        db, workspace_id, installation_id, principal, preview_id, offset, limit
    )


@router.post("/resume/confirm", openapi_extra=json_body(ResumeCommand))
async def confirm_sync_resume(
    workspace_id: UUID, installation_id: UUID, request: Request, principal: Manager, db: Database
) -> dict:
    """Confirm current normal authority and paid rights at the atomic publication commit."""
    exact_query(request)
    body, _ = await bounded_body(request, ResumeCommand)
    return await confirm_resume(
        db,
        workspace_id,
        installation_id,
        principal,
        body.operation_id,
        body.preview_id,
        body.diff_hash,
    )
