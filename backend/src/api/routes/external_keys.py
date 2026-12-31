"""External API Keys Management Routes.

Manage external API keys (OpenAI, Cohere, etc.) with Fernet encryption.
Issue #45: Web UI Endpoint Implementation
Issue #106: Refactored to use consolidated utilities
"""

from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import (
    APIKeyOrSessionUser,
    require_byok_enabled,
    require_workspace_owner,
)
from config.settings import get_settings
from db.base import get_db
from db.constraint_names import (
    EXTERNAL_API_KEYS_WORKSPACE_KEY_NAME_UNIQUE,
    EXTERNAL_API_KEYS_WORKSPACE_PROVIDER_ENABLED_UNIQUE,
    integrity_error_constraint_name,
)
from models.auth import ExternalAPIKey
from services.byok_resolution import accepted_key_kinds, refuse_unaccepted_key_kind
from services.external_key_protection import KeyProtection, evaluate_key_protection
from services.reranker_key_notice import RERANKER_NOTICE_VERSIONS, record_notice, require_notice
from utils import db_transaction, get_user_email, mask_secret
from utils.datetime import to_utc_iso
from utils.logger import get_logger

logger = get_logger(__name__)

# Issue #381: All external API key routes are owner-only.
# External API keys are workspace-level secrets (OpenAI/Cohere/Anthropic credentials)
# that should only be managed by the workspace owner. Viewers, members, and admins
# cannot list/create/update/toggle/delete keys.
# Issue #1167 / v0.42 review #32: the BYOK feature gate now applies only to the
# WRITE paths (create + update), NOT list / toggle-off / delete. Key RESOLUTION
# deliberately keeps using keys stored before the flag was turned off (so live
# embeddings do not break on a flag flip) — but if management were ALSO gated
# off, a customer would have no way to disable or delete a key that is still
# being billed. Keeping list/toggle/delete reachable preserves that control
# without re-enabling provisioning.
# Issue #1613: reachable was not enough — DELETE still refused OPENAI_API_KEY
# unconditionally (PROTECTED_KEYS, #149). Protection is now conditional (see
# services/external_key_protection.py) and never applies with BYOK off, so
# that control covers every stored key.
#
# Dependencies are declared PER-ROUTE (not router-wide) so ordering is explicit:
# on the write paths ``require_byok_enabled`` is listed BEFORE
# ``require_workspace_owner`` so a BYOK-off create/update returns a uniform 404
# before auth runs (no role-dependent 403-vs-404 existence leak). Router-level
# dependencies would run before any per-route dep and defeat that ordering, so
# the owner gate is attached per-route too.
# Issue #3393: storing or enabling a key also needs its kind to be accepted
# (BYOK_KEY_KINDS, 403 BYOK-001) and, for a reranker key, the acknowledgement of
# the provider's notice (422 BYOK-002), recorded with the change. Listing,
# disabling and deleting need neither.
_OWNER_ONLY = [Depends(require_workspace_owner)]
_BYOK_WRITE = [Depends(require_byok_enabled), Depends(require_workspace_owner)]
router = APIRouter(
    prefix="/external-keys",
    tags=["external-keys"],
)


# ============================================================================
# Schemas
# ============================================================================


_ACKNOWLEDGED_NOTICE = Field(
    default=None,
    max_length=64,
    description=(
        "Required to store or enable a Voyage AI or Cohere key: the current version of the "
        "provider's notice (reranker_notices of GET /external-keys), which says that search "
        "queries and the text of candidate memories are sent to the provider. Ignored for "
        "other providers and when a key is disabled."
    ),
)


class ExternalKeyCreate(BaseModel):
    """Create external API key request."""

    key_name: str
    provider: str
    value: str
    enabled: bool = True  # Issue #105
    acknowledged_notice_version: str | None = _ACKNOWLEDGED_NOTICE  # Issue #3393


class ExternalKeyUpdate(BaseModel):
    """Update external API key request."""

    value: str
    acknowledged_notice_version: str | None = _ACKNOWLEDGED_NOTICE  # Issue #3393


class ExternalKeyToggle(BaseModel):
    """Toggle enabled/disabled state (Issue #105)."""

    enabled: bool
    acknowledged_notice_version: str | None = _ACKNOWLEDGED_NOTICE  # Issue #3393


class ExternalKeyResponse(BaseModel):
    """External API key response (masked).

    No ``id``: external keys are addressed by ``key_name`` (#1008 dropped the
    integer primary key from the response).
    """

    key_name: str
    provider: str
    masked_value: str
    user_id: str
    enabled: bool  # Issue #105
    # Issue #1613: true while the key can be neither deleted nor disabled
    # (services/external_key_protection.py). The web UI renders its "Required"
    # badge from this instead of hard-coding the provider.
    is_protected: bool
    created_at: str
    updated_at: str


class ExternalKeyListResponse(BaseModel):
    """External API keys list response."""

    keys: list[ExternalKeyResponse]
    total: int
    # Issue #3393: what this deployment lets the owner store now, and the notice
    # version a reranker key's request has to acknowledge.
    accepted_key_kinds: list[Literal["llm", "embedding", "reranker"]] = Field(
        description=(
            "Kinds of keys that can be stored now (BYOK_KEY_KINDS; empty with ENABLE_BYOK=false)"
        )
    )
    reranker_notices: dict[str, str] = Field(
        description="Current notice version of each reranker provider (voyage, cohere)"
    )


# ============================================================================
# Encryption Helpers (use API_KEY_SECRET via get_encryptor)
# ============================================================================


def encrypt_value(value: str) -> str:
    """Encrypt API key value using API_KEY_SECRET."""
    from utils.encryption import get_encryptor

    return get_encryptor().encrypt(value)


def decrypt_value(encrypted: str) -> str:
    """Decrypt API key value using API_KEY_SECRET."""
    from utils.encryption import get_encryptor

    return get_encryptor().decrypt(encrypted)


# ============================================================================
# Validation Logic (Issue #105)
# ============================================================================

RERANKER_PROVIDERS = {"cohere", "voyage"}


async def validate_reranker_exclusivity(
    db: AsyncSession,
    workspace_id: UUID,
    provider: str,
    enabled: bool,
    exclude_key_id: int | None = None,
) -> None:
    """Ensure only ONE reranker (Cohere OR Voyage) is enabled at a time per workspace.

    Issue #105: Reranker exclusivity validation.
    Issue #385: scoped per workspace — was per user before, because external keys
        are workspace-shared resources now. The partial unique index
        uq_external_api_keys_workspace_provider_enabled only guarantees at most
        one enabled key per (workspace, context, provider) at the DB level — a
        different invariant. This application-layer check is what enforces the
        cross-provider reranker exclusivity (no Cohere AND Voyage enabled
        simultaneously per workspace) and produces a friendly 409 with provider
        details.

    Rules:
    - Only ONE of Cohere/Voyage enabled per workspace
    - Disabling rerankers is always allowed

    Issue #1613: the "OpenAI cannot be disabled" rule that used to live here is
    now ``refuse_disabling_protected_key`` — it depends on the key and the
    deployment, not on the provider alone.

    Args:
        db: Database session
        workspace_id: Workspace UUID — the conflict check is scoped to this workspace.
        provider: Provider name (openai, cohere, voyage)
        enabled: Desired enabled state
        exclude_key_id: Key ID to exclude from conflict check (for updates)

    Raises:
        HTTPException: 409 if reranker conflict
    """
    # Only validate reranker providers (Cohere/Voyage)
    if not enabled or provider not in RERANKER_PROVIDERS:
        return

    # Check for a conflicting enabled reranker in the same workspace.
    conditions = [
        ExternalAPIKey.workspace_id == workspace_id,
        ExternalAPIKey.enabled.is_(True),
        ExternalAPIKey.provider.in_(RERANKER_PROVIDERS),
        ExternalAPIKey.provider != provider,
    ]

    if exclude_key_id:
        conditions.append(ExternalAPIKey.id != exclude_key_id)

    # Existence check only — .limit(1) makes scalar_one_or_none() safe even
    # against legacy/dirty data with multiple matching rows (would otherwise
    # raise MultipleResultsFound → 500).
    result = await db.execute(select(ExternalAPIKey).where(and_(*conditions)).limit(1))
    conflicting_key = result.scalar_one_or_none()

    if conflicting_key:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "reranker_provider_conflict",
                "message": f"Cannot enable {provider.upper()} because "
                f"{conflicting_key.provider.upper()} is already enabled. "
                f"Only ONE reranker (Cohere OR Voyage) can be active at a time.",
                "conflicting_provider": conflicting_key.provider,
                "conflicting_key_name": conflicting_key.key_name,
            },
        )


# ============================================================================
# Conditional protection (Issue #1613)
# ============================================================================


async def _key_protection(
    db: AsyncSession,
    key_name: str,
    workspace_id: UUID,
    *,
    disabling_provider: str | None = None,
) -> KeyProtection:
    """``evaluate_key_protection`` for this deployment's settings.

    ``disabling_provider`` is the key's provider when the request stores it
    disabled, else None. EmbeddingService picks the stored key by provider, so
    the disable guard keeps covering an OpenAI key under another name, as it
    did before #1613. A disable that passes the guard is unprotected under the
    name-based rule too, so the same verdict serves ``is_protected``.
    """
    return await evaluate_key_protection(
        db,
        key_name=key_name,
        workspace_id=workspace_id,
        settings=get_settings(),
        provider=disabling_provider,
    )


def refuse_disabling_protected_key(key_name: str, protection: KeyProtection) -> None:
    """Refuse to store ``key_name`` as disabled while it is protected.

    Issue #1613: replaces the unconditional "OpenAI cannot be disabled" guard.
    Status code and detail shape are unchanged; the message now names what is
    actually using the key.

    Raises:
        HTTPException: 400 ``cannot_disable_embeddings`` when protected.
    """
    if protection.protected:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "cannot_disable_embeddings",
                "message": f"Cannot disable {key_name}: {protection.reason}",
            },
        )


async def _record_notice(
    db: AsyncSession,
    user_id: str,
    workspace_id: UUID,
    context_id: UUID | None,
    notice_version: str | None,
    provider: str,
) -> None:
    """Record the acknowledged notice of a reranker key (#3393); None: no notice."""
    if notice_version is None:
        return
    await record_notice(
        db,
        user_id=user_id,
        workspace_id=workspace_id,
        context_id=context_id,
        provider=provider,
        version=notice_version,
    )


# ============================================================================
# Endpoints
# ============================================================================


@router.get("", response_model=ExternalKeyListResponse, dependencies=_OWNER_ONLY)
async def list_external_keys(
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """List all external API keys for the current workspace.

    Issue #381: owner-only (router-level dependency); members, admins, and viewers
    are rejected with 403 before reaching this handler.
    Issue #385: workspace-scoped — returns every key registered in
    `current_workspace_id` regardless of the original creator's user_id, since
    the workspace owner is the sole manager of these keys.

    Returns masked values for security.
    """
    user_id = user.get("user_id")
    current_workspace_id = user.get("current_workspace_id")

    async with db_transaction(db, "list_external_keys", "Failed to list external API keys"):
        # Issue #385: workspace_id is NOT NULL — every key belongs to exactly one workspace.
        # The router-level require_workspace_owner dep guarantees current_workspace_id is set.
        result = await db.execute(
            select(ExternalAPIKey)
            .where(ExternalAPIKey.workspace_id == current_workspace_id)
            .order_by(ExternalAPIKey.created_at.desc())
        )
        keys = list(result.scalars().all())

        # Decrypt and mask values
        key_responses = []
        for key in keys:
            try:
                decrypted = decrypt_value(key.encrypted_value)
                masked = mask_secret(decrypted)
            except Exception:
                masked = "***ERROR***"

            # Issue #1613: at most one row per workspace is a protection
            # candidate (key_name is unique per workspace), so this costs at
            # most one extra query per list — none on most deployments.
            protection = await _key_protection(db, key.key_name, current_workspace_id)

            key_responses.append(
                ExternalKeyResponse(
                    key_name=key.key_name,
                    provider=key.provider,
                    masked_value=masked,
                    user_id=key.user_id,
                    enabled=key.enabled,  # Issue #105
                    is_protected=protection.protected,
                    created_at=to_utc_iso(key.created_at) or "",
                    updated_at=to_utc_iso(key.updated_at) or "",
                )
            )

        logger.info("external_keys_listed", user_id=user_id, count=len(keys))

        return ExternalKeyListResponse(
            keys=key_responses,
            total=len(keys),
            accepted_key_kinds=cast(
                list[Literal["llm", "embedding", "reranker"]], accepted_key_kinds(get_settings())
            ),
            reranker_notices=RERANKER_NOTICE_VERSIONS,
        )


@router.post("", response_model=ExternalKeyResponse, dependencies=_BYOK_WRITE)
async def create_external_key(
    request: ExternalKeyCreate,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Create a new external API key for the current workspace.

    Issue #381: owner-only (router-level dependency).
    Issue #385: workspace-scoped — the new key is stored with the caller's
    current_workspace_id and context_id=None. Per-workspace uniqueness is
    enforced by (a) the app-layer pre-checks in this handler and (b) the
    partial unique index on (workspace_id, context_id, provider) WHERE enabled=true (NULLS NOT DISTINCT).
    """
    user_id = user.get("user_id")
    user_email = get_user_email(user) or user_id
    current_workspace_id = user.get("current_workspace_id")
    # Issue #3393: before anything is read, so a refusal says nothing about the
    # keys of the workspace.
    refuse_unaccepted_key_kind(request.provider)
    notice_version = require_notice(request.provider, request.acknowledged_notice_version)

    async with db_transaction(db, "create_external_key", "Failed to create external API key"):
        # Issue #385: workspace-scoped duplicate check — name uniqueness is per-workspace.
        # The partial unique index (workspace_id, context_id, provider) WHERE enabled=true (NULLS NOT DISTINCT) gives DB-level
        # enforcement on top; the application-layer check below produces a friendlier 409.
        result = await db.execute(
            select(ExternalAPIKey).where(
                and_(
                    ExternalAPIKey.key_name == request.key_name,
                    ExternalAPIKey.workspace_id == current_workspace_id,
                )
            )
        )
        existing = result.scalar_one_or_none()

        if existing:
            # Issue #223: Don't reveal key name in error message for security
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An API key with this configuration already exists",
            )

        # Issue #385: enforce the partial unique index invariant
        # (workspace_id, context_id, provider) WHERE enabled=true at the application layer too,
        # so an arbitrary key_name (different from a duplicate the SELECT above
        # would have caught) doesn't escape with a 500 from the DB IntegrityError.
        if request.enabled:
            # Existence check only; .limit(1) makes scalar_one_or_none() resilient
            # to legacy/dirty data that has multiple matching rows. Scope the
            # check to context_id IS NULL to match the partial unique index's
            # (workspace_id, context_id, provider) key — create_external_key
            # always stores context_id=None, so a context-scoped enabled key
            # for the same provider legitimately coexists at the DB level and
            # should not block creation of the workspace-scoped fallback.
            dup_result = await db.execute(
                select(ExternalAPIKey)
                .where(
                    and_(
                        ExternalAPIKey.workspace_id == current_workspace_id,
                        ExternalAPIKey.context_id.is_(None),
                        ExternalAPIKey.provider == request.provider,
                        ExternalAPIKey.enabled.is_(True),
                    )
                )
                .limit(1)
            )
            if dup_result.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"An enabled workspace-scoped {request.provider} API key "
                        "already exists in this workspace. Disable it first or "
                        "update its value instead."
                    ),
                )

        # Issue #1613: a protected key cannot be stored disabled either.
        protection = await _key_protection(
            db,
            request.key_name,
            current_workspace_id,
            disabling_provider=None if request.enabled else request.provider,
        )
        if not request.enabled:
            refuse_disabling_protected_key(request.key_name, protection)

        # Validate reranker exclusivity per workspace (Issue #105 / #385).
        await validate_reranker_exclusivity(
            db=db,
            workspace_id=current_workspace_id,
            provider=request.provider,
            enabled=request.enabled,
        )

        # Encrypt value and create key
        encrypted = encrypt_value(request.value)
        await _record_notice(
            db, user_id, current_workspace_id, None, notice_version, request.provider
        )
        new_key = ExternalAPIKey(
            key_name=request.key_name,
            provider=request.provider,
            encrypted_value=encrypted,
            user_id=user_id,
            context_id=None,  # Issue #246: No context assignment
            workspace_id=current_workspace_id,  # Issue #146: Workspace-scoped keys
            enabled=request.enabled,  # Issue #105
            updated_by=user_email,
        )

        db.add(new_key)
        try:
            await db.commit()
        except IntegrityError as exc:
            # Issue #385: a concurrent create could win a race against the
            # partial unique index on (workspace_id, context_id, provider) WHERE enabled=true (NULLS NOT DISTINCT)
            # OR the full unique index on (workspace_id, key_name). Narrow to
            # those two specific constraints so unrelated IntegrityErrors
            # (FK violations, unexpected constraints) still surface as 500 via
            # db_transaction — only the known races become friendly 409s.
            await db.rollback()
            constraint = integrity_error_constraint_name(exc)
            if constraint == EXTERNAL_API_KEYS_WORKSPACE_PROVIDER_ENABLED_UNIQUE:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"An enabled {request.provider} API key already exists in "
                        "this workspace (concurrent create). Disable it first or "
                        "update its value instead."
                    ),
                ) from exc
            if constraint == EXTERNAL_API_KEYS_WORKSPACE_KEY_NAME_UNIQUE:
                # Issue #223: don't reveal the submitted key_name — matches the
                # non-revealing message used by the pre-check on line 281.
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "An API key with this configuration already exists "
                        "(concurrent create). Try a different name or update "
                        "the existing key's value."
                    ),
                ) from exc
            raise
        await db.refresh(new_key)

        logger.info(
            f"external_key_created: key_name={request.key_name}, "
            f"provider={request.provider}, user={user_id}"
        )

        return ExternalKeyResponse(
            key_name=new_key.key_name,
            provider=new_key.provider,
            masked_value=mask_secret(request.value),
            user_id=new_key.user_id,
            enabled=new_key.enabled,  # Issue #105
            is_protected=protection.protected,
            created_at=to_utc_iso(new_key.created_at) or "",
            updated_at=to_utc_iso(new_key.updated_at) or "",
        )


@router.put("/{key_name}", response_model=ExternalKeyResponse, dependencies=_BYOK_WRITE)
async def update_external_key(
    key_name: str,
    request: ExternalKeyUpdate,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Update an external API key value in the current workspace.

    Issue #381: owner-only (router-level dependency).
    Issue #385: workspace-scoped lookup by (key_name, workspace_id). Any owner
    of the workspace can update any key registered in it, including keys
    originally registered by a previous owner.
    """
    user_id = user.get("user_id")
    user_email = get_user_email(user) or user_id
    current_workspace_id = user.get("current_workspace_id")

    async with db_transaction(db, "update_external_key", "Failed to update external API key"):
        # Issue #385: workspace-scoped lookup. Any owner of this workspace can update
        # any key registered in it (including keys originally created by a previous
        # owner) — the previous user_id == caller filter was a creator-only check that
        # broke ownership transitions.
        result = await db.execute(
            select(ExternalAPIKey).where(
                and_(
                    ExternalAPIKey.key_name == key_name,
                    ExternalAPIKey.workspace_id == current_workspace_id,
                )
            )
        )
        key = result.scalar_one_or_none()

        if not key:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"External key '{key_name}' not found",
            )

        # Issue #3393: a new value is stored under the same terms as a new key.
        refuse_unaccepted_key_kind(key.provider)
        notice_version = require_notice(key.provider, request.acknowledged_notice_version)

        # Issue #1613: read-only, reported back as ``is_protected``. Resolved
        # before the write so a failure here cannot follow a committed update.
        protection = await _key_protection(db, key.key_name, current_workspace_id)

        # Encrypt and update
        encrypted = encrypt_value(request.value)
        await _record_notice(
            db, user_id, current_workspace_id, key.context_id, notice_version, key.provider
        )
        key.encrypted_value = encrypted
        key.updated_by = user_email

        await db.commit()
        await db.refresh(key)

        logger.info(f"external_key_updated: key_name={key_name}, user={user_id}")

        return ExternalKeyResponse(
            key_name=key.key_name,
            provider=key.provider,
            masked_value=mask_secret(request.value),
            user_id=key.user_id,
            enabled=key.enabled,  # Issue #105
            is_protected=protection.protected,
            created_at=to_utc_iso(key.created_at) or "",
            updated_at=to_utc_iso(key.updated_at) or "",
        )


@router.patch("/{key_name}/toggle", response_model=ExternalKeyResponse, dependencies=_OWNER_ONLY)
async def toggle_external_key(
    key_name: str,
    request: ExternalKeyToggle,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Toggle enabled/disabled state without re-entering API key value.

    Issue #105: Enable/disable keys for reranker provider switching.
    Issue #246: current_context_id removed - use None

    Rules:
    - A protected key cannot be disabled (Issue #1613: OPENAI_API_KEY, or any
      key whose provider is openai, while OpenAI embeddings are in use — see
      services/external_key_protection.py)
    - Only ONE reranker (Cohere/Voyage) can be enabled at a time

    Issue #381: Owner-only (router-level dependency).
    """
    user_id = user.get("user_id")
    user_email = get_user_email(user) or user_id
    current_workspace_id = user.get("current_workspace_id")

    async with db_transaction(db, "toggle_external_key", "Failed to toggle external API key"):
        # Issue #385: workspace-scoped lookup (see update_external_key for rationale).
        result = await db.execute(
            select(ExternalAPIKey).where(
                and_(
                    ExternalAPIKey.key_name == key_name,
                    ExternalAPIKey.workspace_id == current_workspace_id,
                )
            )
        )
        key = result.scalar_one_or_none()

        if not key:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"External key '{key_name}' not found",
            )

        # Issue #3393: enabling makes recalls use the key, so it needs what
        # storing it needs. Disabling is always possible.
        notice_version = None
        if request.enabled:
            refuse_unaccepted_key_kind(key.provider)
            notice_version = require_notice(key.provider, request.acknowledged_notice_version)

        # Issue #385: enforce the partial unique index invariant
        # (workspace_id, context_id, provider) WHERE enabled=true at the application layer too,
        # so toggling a disabled key to enabled while another enabled key for the
        # same provider exists doesn't surface as a 500 from the DB IntegrityError.
        if request.enabled and not bool(key.enabled):
            # Existence check only — same rationale as create_external_key.
            # Scope to the same context_id as the row being toggled so the
            # pre-check matches the (workspace_id, context_id, provider)
            # partial unique index. key.context_id may be NULL (workspace-
            # scoped) or a context UUID; the comparison handles both via
            # the same IS-NULL-vs-equal split SQLAlchemy applies normally.
            dup_conditions = [
                ExternalAPIKey.workspace_id == current_workspace_id,
                ExternalAPIKey.provider == key.provider,
                ExternalAPIKey.enabled.is_(True),
                ExternalAPIKey.id != key.id,
            ]
            if key.context_id is None:
                dup_conditions.append(ExternalAPIKey.context_id.is_(None))
            else:
                dup_conditions.append(ExternalAPIKey.context_id == key.context_id)
            dup_result = await db.execute(
                select(ExternalAPIKey).where(and_(*dup_conditions)).limit(1)
            )
            if dup_result.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Another enabled {key.provider} API key already exists in "
                        "this workspace. Disable it first before enabling this one."
                    ),
                )

        # Issue #1613: disabling is refused only while the key is protected.
        protection = await _key_protection(
            db,
            key.key_name,
            current_workspace_id,
            disabling_provider=None if request.enabled else key.provider,
        )
        if not request.enabled:
            refuse_disabling_protected_key(key.key_name, protection)

        # Validate reranker exclusivity per workspace (Issue #105 / #385).
        await validate_reranker_exclusivity(
            db=db,
            workspace_id=current_workspace_id,
            provider=key.provider,
            enabled=request.enabled,
            exclude_key_id=key.id,
        )

        await _record_notice(
            db, user_id, current_workspace_id, key.context_id, notice_version, key.provider
        )

        # Update enabled state
        key.enabled = request.enabled
        key.updated_by = user_email
        # Read before the commit: a rollback expires ``key``, and reloading an
        # attribute afterwards fails on an AsyncSession (#2639).
        provider = key.provider

        try:
            await db.commit()
        except IntegrityError as exc:
            # Issue #385: see create_external_key for the same TOCTOU + narrow-
            # constraint rationale. Only the partial unique index becomes a 409;
            # any other IntegrityError still surfaces as 500 via db_transaction.
            await db.rollback()
            if (
                integrity_error_constraint_name(exc)
                == EXTERNAL_API_KEYS_WORKSPACE_PROVIDER_ENABLED_UNIQUE
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Another enabled {provider} API key already exists in "
                        "this workspace (concurrent toggle). Disable it first "
                        "before enabling this one."
                    ),
                ) from exc
            raise
        await db.refresh(key)

        logger.info(
            f"external_key_toggled: key_name={key_name}, provider={key.provider}, "
            f"enabled={key.enabled}, user={user_id}"
        )

        return ExternalKeyResponse(
            key_name=key.key_name,
            provider=key.provider,
            masked_value=mask_secret(decrypt_value(key.encrypted_value)),
            user_id=key.user_id,
            enabled=key.enabled,
            is_protected=protection.protected,
            created_at=to_utc_iso(key.created_at) or "",
            updated_at=to_utc_iso(key.updated_at) or "",
        )


@router.delete("/{key_name}", dependencies=_OWNER_ONLY)
async def delete_external_key(
    key_name: str,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Delete an external API key from the current workspace.

    Issue #381: owner-only (router-level dependency).
    Issue #385: workspace-scoped lookup by (key_name, workspace_id); any owner
    can delete any key registered in the workspace.
    Issue #149 / #1613: a protected key is refused with 400. Membership in
    PROTECTED_KEYS alone no longer protects a key — see
    services/external_key_protection.py.
    """
    user_id = user.get("user_id")
    current_workspace_id = user.get("current_workspace_id")

    async with db_transaction(db, "delete_external_key", "Failed to delete external API key"):
        # Issue #385: workspace-scoped lookup (see update_external_key for rationale).
        result = await db.execute(
            select(ExternalAPIKey).where(
                and_(
                    ExternalAPIKey.key_name == key_name,
                    ExternalAPIKey.workspace_id == current_workspace_id,
                )
            )
        )
        key = result.scalar_one_or_none()

        if not key:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"External key '{key_name}' not found",
            )

        # Issue #149 / #1613: refuse only while something would break without
        # the key. Never the case with BYOK off, so an owner can always
        # withdraw a credential they can no longer replace.
        protection = await _key_protection(db, key.key_name, current_workspace_id)
        if protection.protected:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot delete {key.key_name}: {protection.reason}",
            )

        await db.delete(key)
        await db.commit()

        logger.info(f"external_key_deleted: key_name={key_name}, user={user_id}")

        return {"message": f"External key '{key_name}' deleted successfully"}
