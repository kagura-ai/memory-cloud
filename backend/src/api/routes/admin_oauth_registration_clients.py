"""Admin endpoints for the dynamic client registration allowlist (Issue #3298).

Routes under ``/api/v1/admin/oauth-registration-clients``, behind
``require_admin`` (``AdminUser``): a system admin in
``SYSTEM_ADMIN_MODE=session``, an operator console in ``service`` mode, nobody
in ``off`` mode (the routes then answer 404 and drop out of the OpenAPI
document).

An entry is a name and one or more exact redirect URIs. A client that registers
dynamically (``POST /api/v1/oauth/register``) with a redirect URI that no
built-in client uses is accepted when an enabled entry lists that URI, compared
whole and as written.

- ``GET``: the entries one page at a time, and the built-in clients
  (``builtin``), derived from the constants registration matches against.
- ``POST`` / ``PATCH /{entry_id}`` / ``DELETE /{entry_id}``: write an entry.
  Refusals: 422 ``VAL-001`` for a field that breaks the rules of
  ``auth.oauth_registration_clients``; 409 ``RES-002`` with
  ``details.reason`` (``duplicate_name``, ``duplicate_redirect_uri``,
  ``builtin_collision``) and ``details.field``; 404 ``RES-001`` for an unknown
  id.

Registration reads the entries at every request, so a write applies to the next
registration in every process once the call has answered. Disabling or deleting
an entry stops new registrations only: a client already registered, and its
tokens, keep working.

Every create, change and delete writes an ``audit_logs`` row in the same
transaction and a log line: the actor, the id, the name and, for a change, the
fields that changed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    model_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.oauth import (
    builtin_registration_clients,
    is_builtin_redirect_uri,
    is_reserved_client_name,
)
from auth.dependencies import AdminUser
from auth.oauth_registration_clients import (
    MAX_CLIENT_NAME_LENGTH,
    MAX_REDIRECT_URI_LENGTH,
    MAX_REDIRECT_URIS,
    registration_client_name_problem,
    registration_redirect_uri_problem,
)
from db.base import get_db
from models.api_base import TZAwareBaseModel
from services.oauth_registration_client_service import (
    OAuthRegistrationClientService,
    RegistrationClientActor,
    RegistrationClientView,
    registration_client_conflict,
)
from utils.logger import get_logger
from utils.query_bounds import MAX_OFFSET, NO_NUL_PATTERN

logger = get_logger(__name__)

router = APIRouter(
    prefix="/admin/oauth-registration-clients", tags=["admin-oauth-registration-clients"]
)


# ============================================================================
# Schemas
# ============================================================================


def _valid_name(value: str) -> str:
    problem = registration_client_name_problem(value)
    if problem is not None:
        raise ValueError(f"Invalid name: {problem}")
    return value


def _valid_redirect_uri(value: str) -> str:
    problem = registration_redirect_uri_problem(value)
    if problem is not None:
        raise ValueError(
            f"Invalid redirect URI: {problem}; an exact https URI on a DNS host is required"
        )
    return value


def _no_duplicate(value: list[str]) -> list[str]:
    if len(set(value)) != len(value):
        raise ValueError("Invalid redirect_uris: a URI is listed twice")
    return value


ClientName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=MAX_CLIENT_NAME_LENGTH,
        pattern=NO_NUL_PATTERN,
    ),
    AfterValidator(_valid_name),
    Field(
        description=(
            f"1 to {MAX_CLIENT_NAME_LENGTH} printable characters after trimming, at least one of them a "
            "letter or digit, spaces allowed. "
            "Unique among the entries without regard to case, full-width or half-width form or "
            "repeated spaces. Not the name of a built-in client or a reserved provider value."
        )
    ),
]

RedirectUri = Annotated[
    str,
    StringConstraints(min_length=1, max_length=MAX_REDIRECT_URI_LENGTH, pattern=NO_NUL_PATTERN),
    AfterValidator(_valid_redirect_uri),
    Field(
        description=(
            f"An exact https:// URI of at most {MAX_REDIRECT_URI_LENGTH} ASCII characters on a "
            "DNS host name of two labels or more. A port, a path, a query and a trailing '/' are "
            "allowed: the whole string is compared as written. Not allowed: user information, a "
            "fragment ('#'), '*', a backslash, whitespace, a control character, an IP address, "
            "or a character RFC 3986 requires to be percent-encoded."
        )
    ),
]

RedirectUris = Annotated[
    list[RedirectUri],
    Field(
        min_length=1,
        max_length=MAX_REDIRECT_URIS,
        description=(
            f"1 to {MAX_REDIRECT_URIS} redirect URIs, none listed twice, none in another entry "
            "and none that a built-in client uses."
        ),
        json_schema_extra={"uniqueItems": True},
    ),
    AfterValidator(_no_duplicate),
]


class OAuthRegistrationClientCreateRequest(BaseModel):
    """A new entry. No other key is accepted."""

    model_config = ConfigDict(extra="forbid")

    name: ClientName
    redirect_uris: RedirectUris
    enabled: StrictBool = Field(
        default=True, description="Whether registration accepts the entry's redirect URIs."
    )


class OAuthRegistrationClientUpdateRequest(BaseModel):
    """The fields to change: at least one, never ``null``. No other key is accepted.

    A field left out keeps its value. ``model_fields_set`` tells which were
    sent; the default of an unsent field is a placeholder nothing reads.
    """

    model_config = ConfigDict(extra="forbid", json_schema_extra={"minProperties": 1})

    name: ClientName = Field(default_factory=str)
    redirect_uris: RedirectUris = Field(
        default_factory=list, description="Replaces the whole list, order included."
    )
    enabled: StrictBool = Field(
        default_factory=bool, description="Whether registration accepts the entry's redirect URIs."
    )

    @model_validator(mode="after")
    def _at_least_one_field(self) -> OAuthRegistrationClientUpdateRequest:
        if not self.model_fields_set:
            raise ValueError("At least one of name, redirect_uris and enabled must be provided")
        return self


class OAuthRegistrationClientResponse(TZAwareBaseModel):
    """An entry.

    ``created_by`` / ``updated_by``: the admin's user id, or
    ``operator:<address>`` in ``SYSTEM_ADMIN_MODE=service``; ``null`` once that
    account is deleted.
    """

    id: UUID
    name: str
    redirect_uris: list[str]
    enabled: bool
    created_by: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime


class BuiltinRegistrationClientResponse(BaseModel):
    """A client registration accepts without an entry (read only).

    ``redirect_uris``: its exact callbacks (empty when it is matched by rule
    only). ``rule``: how else it is matched, or ``null``.
    """

    name: str
    redirect_uris: list[str]
    rule: str | None


class OAuthRegistrationClientListResponse(BaseModel):
    """One page of the entries; ``total`` counts every entry.

    ``builtin`` is the same on every page and not counted in ``total``.
    """

    items: list[OAuthRegistrationClientResponse]
    total: int
    limit: int
    offset: int
    builtin: list[BuiltinRegistrationClientResponse]


def _response(view: RegistrationClientView) -> OAuthRegistrationClientResponse:
    return OAuthRegistrationClientResponse(
        id=view.id,
        name=view.name,
        redirect_uris=view.redirect_uris,
        enabled=view.enabled,
        created_by=view.created_by,
        updated_by=view.updated_by,
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


def _actor(admin: dict, request: Request) -> RegistrationClientActor:
    """The admin's user id and email (both ``operator:<address>`` for an operator)."""
    user_id = str(admin["user_id"])
    return RegistrationClientActor(
        user_id=user_id,
        email=str(admin.get("email") or user_id),
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


def _refuse_builtin_name(name: str) -> None:
    if is_reserved_client_name(name):
        raise registration_client_conflict(
            "builtin_collision",
            "name",
            "name: this name belongs to a built-in client or is reserved",
        )


def _refuse_builtin_redirect_uris(redirect_uris: list[str]) -> None:
    if any(is_builtin_redirect_uri(uri) for uri in redirect_uris):
        raise registration_client_conflict(
            "builtin_collision",
            "redirect_uris",
            "redirect_uris: a built-in client already uses one of these redirect URIs",
        )


# ============================================================================
# Routes
# ============================================================================


@router.get("", response_model=OAuthRegistrationClientListResponse)
async def list_oauth_registration_clients(
    admin: AdminUser,
    db: AsyncSession = Depends(get_db),
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> OAuthRegistrationClientListResponse:
    """List the entries one page at a time, newest first, with the built-in clients.

    Ordered by ``created_at`` descending, then ``id``. ``total`` counts every
    entry. ``builtin`` lists the clients accepted without an entry; it is
    neither paged nor counted.
    """
    views, total = await OAuthRegistrationClientService(db).list_entries(limit=limit, offset=offset)
    return OAuthRegistrationClientListResponse(
        items=[_response(view) for view in views],
        total=total,
        limit=limit,
        offset=offset,
        builtin=[
            BuiltinRegistrationClientResponse(
                name=client.name, redirect_uris=list(client.redirect_uris), rule=client.rule
            )
            for client in builtin_registration_clients()
        ],
    )


@router.post(
    "", response_model=OAuthRegistrationClientResponse, status_code=status.HTTP_201_CREATED
)
async def create_oauth_registration_client(
    payload: OAuthRegistrationClientCreateRequest,
    request: Request,
    admin: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> OAuthRegistrationClientResponse:
    """Allow a client to register dynamically with exactly these redirect URIs.

    Applies to the next registration once this has answered.

    Raises:
        ConflictError: 409 ``RES-002``; ``details.reason`` is
            ``duplicate_name``, ``duplicate_redirect_uri`` or
            ``builtin_collision``, ``details.field`` the field concerned.
    """
    _refuse_builtin_name(payload.name)
    _refuse_builtin_redirect_uris(payload.redirect_uris)
    actor = _actor(admin, request)
    service = OAuthRegistrationClientService(db)
    await service.begin_write(actor)
    view = await service.create(
        name=payload.name,
        redirect_uris=payload.redirect_uris,
        enabled=payload.enabled,
        actor=actor,
    )
    await db.commit()
    logger.info(
        "oauth_registration_client_created",
        actor=actor.user_id,
        entry_id=str(view.id),
        entry_name=view.name,
    )
    return _response(view)


@router.patch("/{entry_id}", response_model=OAuthRegistrationClientResponse)
async def update_oauth_registration_client(
    entry_id: UUID,
    payload: OAuthRegistrationClientUpdateRequest,
    request: Request,
    admin: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> OAuthRegistrationClientResponse:
    """Change an entry; a request that changes nothing answers it as it is.

    ``redirect_uris`` replaces the whole list. ``enabled: false`` stops new
    registrations only: clients already registered keep working.

    Raises:
        NotFoundException: 404 ``RES-001``.
        ConflictError: 409 ``RES-002``, as on create.
    """
    sent = payload.model_fields_set
    name = payload.name if "name" in sent else None
    redirect_uris = payload.redirect_uris if "redirect_uris" in sent else None
    actor = _actor(admin, request)
    service = OAuthRegistrationClientService(db)
    await service.begin_write(actor)
    current = await service.get(entry_id)
    # Only a value that changes is checked: an entry a later release's built-in
    # client overlaps can still be renamed, disabled or read back.
    if name is not None and name != current.name:
        _refuse_builtin_name(name)
    if redirect_uris is not None:
        _refuse_builtin_redirect_uris(
            [uri for uri in redirect_uris if uri not in current.redirect_uris]
        )
    view, changed = await service.update(
        entry_id,
        name=name,
        redirect_uris=redirect_uris,
        enabled=payload.enabled if "enabled" in sent else None,
        actor=actor,
    )
    await db.commit()
    if changed:
        logger.info(
            "oauth_registration_client_updated",
            actor=actor.user_id,
            entry_id=str(view.id),
            entry_name=view.name,
            changed_fields=changed,
        )
    return _response(view)


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_oauth_registration_client(
    entry_id: UUID,
    request: Request,
    admin: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete an entry. Stops new registrations only; registered clients keep working.

    Raises:
        NotFoundException: 404 ``RES-001``.
    """
    actor = _actor(admin, request)
    service = OAuthRegistrationClientService(db)
    await service.begin_write(actor)
    name = await service.delete(entry_id, actor=actor)
    await db.commit()
    logger.info(
        "oauth_registration_client_deleted",
        actor=actor.user_id,
        entry_id=str(entry_id),
        entry_name=name,
    )
