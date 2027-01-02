"""API routes for context search configuration management.

Issue #130: Context-scoped Search & Reranker Settings UI
Provides REST API endpoints for managing context-level hybrid search and reranker settings.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import APIKeyOrSessionUser, SessionUser
from config.constants import EMBEDDING_MODEL_REGISTRY
from config.settings import get_settings
from db.base import get_db
from db.qdrant import chunk_points_supported
from models.api_base import TZAwareBaseModel
from models.config import ContextSearchConfig
from models.schemas import ContextSearchConfigResponse, ContextSearchConfigUpdate
from repositories.config_repository import ContextSearchConfigRepository
from services.capacity_lock import CapacityPolicy
from services.content_chunk_policy import (
    ContentChunksStatus,
    content_chunks_gated,
    content_chunks_status,
)
from services.operation_history_writer import record_operation
from services.permission_service import (
    PermissionService,
    check_content_chunks_change,
    check_lane_settings_change,
    check_user_facts_lane_change,
    gate_content_chunks_change,
    gate_lane_settings_change,
    gate_user_fact_mark_change,
    gate_user_facts_lane_change,
    lane_settings_changed,
    log_user_fact_mark_change,
    user_facts_lane_owner_only,
)
from services.reranker_service import reported_key_reranker
from services.search_diagnosis import diagnose_context, is_query_cancel
from services.search_service import resolve_fusion
from services.sleep_jobs_policy import (
    SLEEP_LANE_PICKER,
    SLEEP_LANE_QUESTIONS,
    SLEEP_TOPIC_BUNDLES,
    STATE_DEPLOYMENT_OFF,
    STATE_OFF,
    job_states,
    jobs_enabled,
    stored_switch,
)
from services.user_fact_mark_policy import reported_mark_state, stored_mark_setting
from utils.exceptions import (
    AuthorizationError,
    MemoryCloudException,
    SearchDiagnosisTimeoutError,
)
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/contexts", tags=["context-search-config"])


async def build_search_config_response(
    repo: ContextSearchConfigRepository,
    perm_service: PermissionService,
    user_id: str,
    context_id: UUID,
    config: ContextSearchConfig,
) -> ContextSearchConfigResponse:
    """The search-config response, with the server-computed #2015 fields (D7).

    Shared by GET, PUT and reset. ``content_chunks_can_change`` is the PUT's
    own rule, asked of the caller: the owner rule, and to turn the flag on the
    store, the plan and the cap (#2103; turning it off is always allowed).
    ``content_chunks_backfill_pending`` is counted only while the flag is on.
    #2103 / #2080 add whether the chunks are active, the plan's cap, the
    workspace's count and why the toggle is disabled. They inform the UI —
    the PUT checks all of it again. #3076 adds
    ``user_fact_mark_state`` (whether the deployment runs the user-fact mark
    for the context's workspace; null when the plan read failed).
    #3245 adds ``lane_settings_can_change``: the PUT's own check of the
    lane caps and the Sleep job switches (``check_lane_settings_change``),
    asked as for a job switch, the stricter of the two rules: true only
    where a PUT changing any of the five would be accepted.
    #3393 adds ``external_reranker_provider`` and ``reranker_key_provider``
    (``reported_key_reranker``).
    """
    try:
        await check_content_chunks_change(perm_service, user_id, context_id)
        owner = True
    except AuthorizationError:
        owner = False
    try:
        await check_lane_settings_change(perm_service, user_id, context_id, job_switch=True)
        lane_settings_can_change = True
    except AuthorizationError:
        lane_settings_can_change = False
    stored = config.content_chunks_enabled is True
    try:
        # A savepoint: the PUT has already committed, and a failed count must
        # not turn its response into a 500. The fallback has no counts, so
        # where gated it reads inactive / not enable-able (the PUT re-checks).
        async with repo.db.begin_nested():
            chunks = await content_chunks_status(
                repo.db, context_id, stored=stored, include_usage=True
            )
    except Exception as e:  # noqa: BLE001 — informational fields only
        logger.warning(
            "content_chunks_status_load_failed",
            context_id=str(context_id),
            error_class=type(e).__name__,
        )
        chunks = ContentChunksStatus(
            stored=stored, supported=chunk_points_supported(), gated=content_chunks_gated()
        )
    can_change = owner and (stored or chunks.can_enable)
    reason = chunks.reason or (None if owner else "permission")
    model = config.embedding_model
    provider = (
        EMBEDDING_MODEL_REGISTRY[model][1]
        if model in EMBEDDING_MODEL_REGISTRY
        else get_settings().embedding_provider
    )
    pending = (
        await repo.content_chunk_backfill_pending(context_id)
        if config.content_chunks_enabled is True
        else 0
    )
    external_reranker, reranker_key = await reported_key_reranker(repo.db, context_id, config)
    return ContextSearchConfigResponse.model_validate(config).model_copy(
        update={
            # #3393: the key-based reranker in use, and the key it would use.
            "external_reranker_provider": external_reranker,
            "reranker_key_provider": reranker_key,
            # #2980: the fusion a hybrid search of this context uses now.
            "fusion_effective": resolve_fusion(config, get_settings().hybrid_fusion),
            "content_chunks_can_change": can_change,
            "content_chunks_supported": chunk_points_supported(),
            "embedding_provider": provider,
            "content_chunks_backfill_pending": pending,
            "content_chunks_effective": chunks.effective,
            "content_chunks_limit": chunks.limit,
            "content_chunks_in_use": chunks.in_use or 0,
            "content_chunks_disabled_reason": reason,
            # #3245: whether the PUT takes a change of the lane settings.
            "lane_settings_can_change": lane_settings_can_change,
            # #3076: in a savepoint; a failed plan read answers null.
            # #3095: the context's own setting comes after availability.
            "user_fact_mark_state": await reported_mark_state(
                repo.db, context_id, setting=stored_mark_setting(config)
            ),
            # #3245: why each experimental Sleep job does or does not run.
            "sleep_jobs_state": await reported_sleep_jobs_state(repo.db, context_id, config),
        }
    )


# #3245: the job switches this API exposes, in the order of the jobs.
_REST_JOB_SWITCHES: tuple[str, ...] = (SLEEP_LANE_PICKER, SLEEP_LANE_QUESTIONS, SLEEP_TOPIC_BUNDLES)


async def reported_sleep_jobs_state(
    db: AsyncSession, context_id: UUID, config: ContextSearchConfig
) -> dict[str, str] | None:
    """``sleep_jobs_state`` (#3245): ``sleep_jobs_policy.job_states`` for the
    switches this API exposes.

    No statement while each of them is off (each reads ``off``) or while the
    deployment switch is off (each switch that is on reads
    ``deployment_off``); otherwise the context and its workspace are read in
    a savepoint, and a failed read answers null, as ``user_fact_mark_state``
    does.
    """
    if all(stored_switch(config, name) in (False, "off") for name in _REST_JOB_SWITCHES):
        return dict.fromkeys(_REST_JOB_SWITCHES, STATE_OFF)
    if not jobs_enabled():
        return {
            name: STATE_OFF
            if stored_switch(config, name) in (False, "off")
            else STATE_DEPLOYMENT_OFF
            for name in _REST_JOB_SWITCHES
        }
    from models.auth import Context, Workspace

    try:
        async with db.begin_nested():
            context = await db.get(Context, context_id)
            if context is None:
                return None
            workspace = await db.get(Workspace, context.workspace_id)
            states = await job_states(db, context, workspace, config)
    except Exception as e:  # noqa: BLE001 — informational field only
        logger.warning(
            "sleep_jobs_state_load_failed",
            context_id=str(context_id),
            error_class=type(e).__name__,
        )
        return None
    return {name: states[name] for name in _REST_JOB_SWITCHES}


@router.get("/{context_id}/search-config", response_model=ContextSearchConfigResponse)
async def get_context_search_config(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Get context search configuration.

    Retrieves hybrid search weights, fetch factor, and reranker settings for a context.

    Args:
        context_id: Context UUID
        current_user: Current authenticated user
        db: Database session

    Returns:
        ContextSearchConfigResponse with all settings

    Raises:
        HTTPException: 404 if context not found
    """
    user_id = user.get("user_id")
    logger.info("get_search_config_requested", user_id=user_id, context_id=str(context_id))

    try:
        # Check context write permission (owner/editor only)
        perm_service = PermissionService(db)
        await perm_service.check_context_write(
            user_id,
            context_id,
            capacity=CapacityPolicy.ALLOWED,
            # #963: a workspace-scoped key stays in its own workspace.
            key_workspace_id=user.get("api_key_workspace_id"),
        )

        repo = ContextSearchConfigRepository(db)
        config = await repo.create_or_get(context_id)

        logger.info(
            "get_search_config_success",
            user_id=user_id,
            context_id=str(context_id),
            semantic_weight=float(config.semantic_weight),
            fetch_factor=config.fetch_factor,
        )

        return await build_search_config_response(repo, perm_service, user_id, context_id, config)

    except (HTTPException, MemoryCloudException):
        raise
    except Exception as e:
        logger.error(
            "get_search_config_failed",
            user_id=user_id,
            context_id=str(context_id),
            error=str(e),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve search configuration",
        ) from e


class SearchDiagnosisOrigins(TZAwareBaseModel):
    """Live memories of the context by where they came from (#3101)."""

    remembered: int
    resource: int
    turn: int


class SearchDiagnosisTypeCount(TZAwareBaseModel):
    """One memory type and its live memories."""

    type: str
    count: int


class SearchDiagnosisOtherTypes(TZAwareBaseModel):
    """The types past the listed ones: how many, and their memories."""

    types: int
    count: int


class SearchDiagnosisSample(TZAwareBaseModel):
    """The text sample: the newest memories not from a connected source."""

    rows: int
    limit: int
    content_chars: int
    cjk: int
    code_like: int


class SearchDiagnosisResponse(TZAwareBaseModel):
    """What a context holds, as counts, to help choose its search settings (#3101)."""

    context_id: UUID
    memories: int
    origins: SearchDiagnosisOrigins
    types: list[SearchDiagnosisTypeCount]
    other_types: SearchDiagnosisOtherTypes
    not_embedded: int
    text_sample: SearchDiagnosisSample


@router.get(
    "/{context_id}/search-config/diagnosis",
    response_model=SearchDiagnosisResponse,
)
async def get_search_diagnosis(
    context_id: UUID,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> SearchDiagnosisResponse:
    """What the context holds, as counts (#3101).

    The context's live memories by origin (written by clients, indexed from a
    connected source, stored conversation turns), the ten most common types,
    how many are not in the search index in their current form, and of the
    200 newest memories not from a connected source, how many contain kana or
    kanji and how many a code-like token. In a private context only the
    caller's memories (and their linked accounts') are counted. Session only;
    context editor or above; computed per request, never cached; served while
    the workspace is capacity-locked (read-only metadata).

    Raises:
        NotFoundException: 404 for a context the caller cannot reach.
        AuthorizationError: 403 below context editor.
        SearchDiagnosisTimeoutError: 503 when a statement hit its timeout.
    """
    user_id = user["user_id"]
    context = await PermissionService(db).check_context_write(
        user_id,
        context_id,
        capacity=CapacityPolicy.ALLOWED,
        key_workspace_id=user.get("api_key_workspace_id"),
    )
    try:
        counts = await diagnose_context(db, context, user_id=user_id)
    except DBAPIError as exc:
        if not is_query_cancel(exc):
            raise
        await db.rollback()
        raise SearchDiagnosisTimeoutError() from exc
    return SearchDiagnosisResponse.model_validate({"context_id": context_id, **counts})


@router.put("/{context_id}/search-config", response_model=ContextSearchConfigResponse)
async def update_context_search_config(
    context_id: UUID,
    update_data: ContextSearchConfigUpdate,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Update context search configuration.

    Updates hybrid search weights, fetch factor, and/or reranker settings.
    Validates that weights sum to 1.0 and model matches provider.

    Context owners and editors may change every field except
    ``content_chunks_enabled``: changing it (on or off) takes the context
    owner or a workspace owner/admin, since turning it on sends memory content
    to the embedding and rerank providers (#2015). While
    the deployment's user-fact mark is on, ``user_facts_lane`` follows the same
    rule (#3068): the lane switch then sends the context's memory text to the
    judge model. Changing ``user_fact_mark`` (#3095) takes the context owner
    or a workspace owner/admin in every deployment state (403 ``AUTH-101``
    for an editor). So does changing ``user_facts_lane_rows`` or
    ``user_facts_lane_chars`` (#3245, reason ``lane_settings_owner_only``); an
    explicit null clears a cap. Sending the stored value is not a change and
    is allowed. A real change of a lane setting writes one ``context.updated``
    operation-history event naming the fields, in the write's commit.

    Args:
        context_id: Context UUID
        update_data: Configuration update request
        current_user: Current authenticated user
        db: Database session

    Returns:
        Updated ContextSearchConfigResponse

    Raises:
        HTTPException: 400 if validation fails, 403 if the caller may not
            change content_chunks_enabled, 404 if context not found, 500 on error
        ValidationError: 422 when turning content_chunks_enabled on with the
            LanceDB vector store, which has no content chunk vectors (#2072),
            or when choosing ``self_hosted`` on a deployment that has no
            reranker of its own
        FeatureNotAvailableError: 403 ``FEAT-001`` when turning it on on a plan
            without ``content_chunks`` (only where CONTENT_CHUNKS_REQUIRE_PLAN
            is on, #2103)
        QuotaExceededError: 429 ``QUOTA-001`` when turning it on with the
            workspace at the plan's ``max_content_chunk_contexts`` (likewise).
    """
    user_id = user.get("user_id")
    logger.info(
        "update_search_config_requested",
        user_id=user_id,
        context_id=str(context_id),
        updates=update_data.model_dump(exclude_unset=True),
    )

    try:
        # Check context write permission (owner/editor only)
        perm_service = PermissionService(db)
        await perm_service.check_context_write(
            user_id,
            context_id,
            capacity=CapacityPolicy.BLOCKED,
            # #963: a workspace-scoped key stays in its own workspace.
            key_workspace_id=user.get("api_key_workspace_id"),
        )
        # #1941/#1948: search settings are writes the MCP twin
        # (update_search_config) refuses on a capacity-locked workspace — the
        # write check above carries CapacityPolicy.BLOCKED.

        # Pydantic will automatically validate on model creation
        # Update config
        repo = ContextSearchConfigRepository(db)
        # #2015: changing content_chunks_enabled takes the context owner (or a
        # workspace owner/admin); the stored value is a no-op and not written.
        current = await repo.get_by_context(context_id)
        # #3068: while the user-fact mark is on, changing user_facts_lane takes
        # the context owner too. First: it takes no lock, so an editor's 403
        # never reaches the cap lock of the gate below.
        update_data = await gate_user_facts_lane_change(
            perm_service,
            user_id,
            context_id,
            update_data,
            current_enabled=getattr(current, "user_facts_lane", False) is True,
        )
        # #3095: changing user_fact_mark takes the context owner. Before the chunk
        # gate: it takes no lock, so an editor's 403 never reaches the cap lock.
        update_data = await gate_user_fact_mark_change(
            perm_service,
            user_id,
            context_id,
            update_data,
            current=stored_mark_setting(current),
        )
        # #3245: changing a lane cap takes the context owner. Before the chunk
        # gate for the same reason: it takes no lock.
        update_data = await gate_lane_settings_change(
            perm_service, user_id, context_id, update_data, current=current
        )
        # Fail closed: a missing row is the default (off), so the gate always
        # runs before any write path is reached.
        current_enabled = current is not None and current.content_chunks_enabled is True
        update_data = await gate_content_chunks_change(
            perm_service,
            user_id,
            context_id,
            update_data,
            current_enabled=current_enabled,
        )
        # #3245: a real change of a lane setting (the gate above dropped the
        # stored values) is recorded with the write: repo.update commits it.
        # ``current`` is read without a row lock (as for user_fact_mark), so
        # two concurrent PUTs of the same change may each record one event;
        # the second write changes nothing.
        changed_lane_settings = lane_settings_changed(update_data)
        if changed_lane_settings:
            record_operation(
                db,
                operation="context.updated",
                actor_user_id=user_id,
                context_id=context_id,
                target_id=context_id,
                changed_fields=changed_lane_settings,
            )
        config = await repo.update(context_id, update_data)
        # #3095: written and committed; nothing is logged when a gate above or
        # the write raised.
        log_user_fact_mark_change(update_data, user_id=user_id, context_id=context_id)

        logger.info(
            "update_search_config_success",
            user_id=user_id,
            context_id=str(context_id),
            semantic_weight=float(config.semantic_weight),
            bm25_weight=float(config.bm25_weight),
            fetch_factor=config.fetch_factor,
            use_rerank=config.use_rerank,
        )

        return await build_search_config_response(repo, perm_service, user_id, context_id, config)

    except (HTTPException, MemoryCloudException):
        raise
    except ValueError as e:
        logger.error(
            "update_search_config_not_found",
            user_id=user_id,
            context_id=str(context_id),
            error=str(e),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except Exception as e:
        logger.error(
            "update_search_config_failed",
            user_id=user_id,
            context_id=str(context_id),
            error=str(e),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update search configuration",
        ) from e


@router.post("/{context_id}/search-config/reset", response_model=ContextSearchConfigResponse)
async def reset_context_search_config(
    context_id: UUID,
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Reset context search configuration to defaults.

    Resets all settings to default values:
    - semantic_weight: 0.6
    - bm25_weight: 0.4
    - fetch_factor: 3
    - use_rerank / reranker_provider / reranker_model: the deployment default
      (DEFAULT_USE_RERANK / DEFAULT_RERANKER_PROVIDER / DEFAULT_RERANKER_MODEL,
      #1572; unset: false / 'voyage' / 'rerank-3-lite')
    - content_chunks_enabled: false — while it is on, that is a change and takes
      the context owner or a workspace owner/admin (#2015)
    - fusion: 'auto' (#2980)
    - user_facts_lane: false (#3014) — while the deployment's user-fact mark
      is on and the lane is on, that is a change and takes the context owner
      or a workspace owner/admin (#3068)
    - user_fact_mark: kept as stored (#3095)
    - user_facts_lane_rows / user_facts_lane_chars: kept as stored (#3245)

    Args:
        context_id: Context UUID
        current_user: Current authenticated user
        db: Database session

    Returns:
        Reset ContextSearchConfigResponse

    Raises:
        HTTPException: 403 if content_chunks_enabled is on (or
            user_facts_lane, while the user-fact mark is on) and the caller is
            not the context owner, 404 if context not found, 500 on error
    """
    user_id = user.get("user_id")
    logger.info("reset_search_config_requested", user_id=user_id, context_id=str(context_id))

    try:
        # Check context write permission (owner/editor only)
        perm_service = PermissionService(db)
        await perm_service.check_context_write(
            user_id,
            context_id,
            capacity=CapacityPolicy.BLOCKED,
            # #963: a workspace-scoped key stays in its own workspace.
            key_workspace_id=user.get("api_key_workspace_id"),
        )

        repo = ContextSearchConfigRepository(db)
        # #2015: a reset turns content_chunks_enabled off. While it is on that
        # is a change and takes the context owner (or a workspace owner/admin);
        # while it is off the reset does not write the flag at all.
        current = await repo.get_by_context(context_id)
        chunks_on = current is not None and current.content_chunks_enabled is True
        if chunks_on:
            await check_content_chunks_change(perm_service, user_id, context_id)
        # #3068: while the user-fact mark is on, the user facts lane on the
        # same rule; with the mark off the reset turns it off as before.
        lane_on = getattr(current, "user_facts_lane", False) is True
        lane_owner_only = user_facts_lane_owner_only()
        if lane_on and lane_owner_only:
            await check_user_facts_lane_change(perm_service, user_id, context_id)
        config = await repo.reset_to_default(
            context_id,
            reset_content_chunks=chunks_on,
            # Mark on and the lane off: not a change, so not written (a
            # concurrent owner enable is not undone by an editor's reset).
            reset_user_facts_lane=lane_on or not lane_owner_only,
        )

        logger.info("reset_search_config_success", user_id=user_id, context_id=str(context_id))

        return await build_search_config_response(repo, perm_service, user_id, context_id, config)

    except (HTTPException, MemoryCloudException):
        raise
    except ValueError as e:
        logger.error(
            "reset_search_config_not_found",
            user_id=user_id,
            context_id=str(context_id),
            error=str(e),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except Exception as e:
        logger.error(
            "reset_search_config_failed",
            user_id=user_id,
            context_id=str(context_id),
            error=str(e),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reset search configuration",
        ) from e
