"""Memory API routes.

Implements remember(), recall(), forget(), reference() endpoints.
Issue #1 - Core Memory APIs
"""

from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.profile_read_views import profile_memory
from api.tag_groups_query import TagGroupsParam, tag_groups_param
from auth.dependencies import APIKeyOrSessionUser
from auth.profile_reads import read_context, read_workspace
from config.constants import NEVER_DELIVERED_AGE_DAYS
from db.base import get_db
from models.memory import (
    DELIVERY_MODE_ON_RECALL,
    MEMORY_TYPE_CONVERSATION,
    Memory,
    not_turn_row_predicate,
)
from models.schemas import (
    ExploreRequest,
    ExploreResponse,
    ForgetBulkRequest,
    ForgetBulkResponse,
    ForgetRequest,
    ForgetResponse,
    LoadGuardrailsRequest,
    LoadGuardrailsResponse,
    LoadPinnedRequest,
    LoadPinnedResponse,
    MemoryRevisionsResponse,
    MemoryStatsResponse,
    PatchMemoryRequest,
    RecallRequest,
    RecallResponse,
    ReferenceRequest,
    ReferenceResponse,
    RememberRequest,
    RememberResponse,
    RestoreMemoryResponse,
    decode_forget_bulk_cursor,
    encode_forget_bulk_cursor,
)
from services.agent_binding_service import binding_memory_sql_predicate
from services.capacity_lock import CapacityPolicy
from services.identity_link_service import owned_by
from services.measurement_service import count_measurements_by_memory
from services.memory_cap_refusal import is_memory_cap, memory_cap_fields, refusal_message
from services.memory_listing import (
    DIRECTIONS,
    compile_memory_filters,
    listing_order,
    listing_scope,
    tag_groups_predicates,
)
from services.memory_service import MemoryService
from services.memory_source import (
    SOURCE_REF_FILTER_PATTERN,
    public_source_ref,
    source_ref_predicate,
)
from services.never_delivered import never_delivered_predicates
from services.permission_service import PermissionService, reachable_memory_filter
from services.sleep_jobs_policy import own_credential
from services.workspace_side import additional_profile
from utils.datetime import DateArgumentError, to_utc_iso, utcnow
from utils.event_dates import event_row_kwargs
from utils.exceptions import (
    MemoryCloudException,
    NotFoundException,
    QuotaExceededError,
    ValidationError,
)
from utils.logger import get_logger
from utils.observed_at import observed_at_from_details
from utils.query_log import query_log_fields
from utils.recall_order import date_ordered

logger = get_logger(__name__)

router = APIRouter(tags=["memory"])


# ============================================================================
# Dependency Injection
# ============================================================================


async def get_memory_service(db: AsyncSession = Depends(get_db)) -> MemoryService:
    """Get MemoryService instance.

    Args:
        db: Database session

    Returns:
        MemoryService instance
    """
    return MemoryService(db)


MemoryServiceDep = Annotated[MemoryService, Depends(get_memory_service)]


# ============================================================================
# Memory API Endpoints
# ============================================================================


@router.post("/remember", response_model=RememberResponse)
async def remember(
    request: RememberRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
):
    """Store new memory with 3-layer architecture.

    Issue #1 specification:
    - Layer 1: summary (Embedding化、検索用)
    - Layer 2: context_summary (文脈説明)
    - Layer 3: content + details (完全詳細)

    Request:
        {
            "summary": "認証エラー修正。JWTトークン有効期限チェック追加。",
            "context_summary": "ユーザーからログイン失敗の報告があり...",
            "content": "auth.pyのverify_token関数にexpired_atの検証を追加",
            "details": {"code_diff": "...", "test_results": "..."},
            "type": "code",
            "importance": 0.8,
            "tags": ["python", "authentication"],
            "context": {"context_id": "my-context"}
        }

    Response:
        {
            "status": "success",
            "memory_id": "uuid",
            "scope": "working",
            "persistence": {
                "scope": "working",
                "committed": true,
                "promotes_via": "sleep_consolidation",
                "consolidation_archive_min_age_days": null,
                "detail": "..."
            }
        }

    The memory is committed before this returns; ``scope`` selects the
    consolidation lifecycle, not whether it was stored. ``persistence``
    describes that lifecycle for this deployment and is null when the scope
    cannot be classified. A memory is kept until deleted, so its
    ``consolidation_archive_min_age_days`` is always null — see
    ``services.persistence``.

    ``observations`` with an ``idempotency_key`` (#3345) stores 1-50 numbers
    with the memory in one transaction. The response adds their ids in
    ``measurement_ids``; the same request again returns the same ids with
    ``replayed: true`` and writes nothing, another request under the key is
    409 (``RES-002``, reason ``idempotency_key_reused``).

    Example:
        POST /api/v1/memory/remember
        Authorization: Bearer <session_token>
    """
    logger.info(
        "remember_request",
        user_id=user["user_id"],
        type=request.type,
        importance=request.importance,
    )

    # Issue #82: Pass current context ID for context-based collection
    # Issue #146: Pass current workspace ID for workspace-scoped API keys
    # Issue #273: Use context_id from request.context dict (if provided)
    raw_context_id = request.context.get("context_id") if request.context else None
    context_id: UUID | None = None
    if raw_context_id is not None:
        # Parsed up front, as /recall does: a non-UUID is a 422, and the
        # service compares the id as a UUID.
        try:
            context_id = (
                raw_context_id if isinstance(raw_context_id, UUID) else UUID(str(raw_context_id))
            )
        except (ValueError, AttributeError, TypeError) as e:
            raise ValidationError(
                f"context_id must be a valid UUID: {raw_context_id!r}", field="context_id"
            ) from e
    try:
        result = await memory_service.remember(
            request,
            user_id=user["user_id"],
            client=user.get("client", "web"),
            current_context_id=context_id,
            current_workspace_id=user.get("current_workspace_id"),  # NEW: Issue #146
            # Issue #963/#1281 item 2: confine a workspace-scoped key to its own
            # workspace (pure key scope; None for OAuth/session/global-key).
            key_workspace_id=user.get("api_key_workspace_id"),
            private_workspace_id=request.private_workspace_id,
        )
    except QuotaExceededError as e:
        if is_memory_cap(e):
            # #3022: the total cap names the caller's never-delivered memories
            # in the target context (``details.never_delivered_count``, with
            # a sentence in the message when above 0). Read after the refused
            # transaction is rolled back, so the workspace row lock is free.
            db = memory_service.db
            await db.rollback()
            fields = await memory_cap_fields(db, e, user_id=user["user_id"])
            e.details.update(fields)
            e.message = refusal_message(e.message, fields.get("never_delivered_count"))
            e.args = (e.message,)
        raise
    except ValueError as e:
        # MemoryService raises ValueError as its "bad request" signal (e.g. an
        # invalid type="time" details.trigger). Map it to 422 rather than
        # letting it surface as an unhandled 500.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    return result


@router.post("/reference", response_model=ReferenceResponse)
async def reference(
    request: ReferenceRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
    db: AsyncSession = Depends(get_db),
):
    """Get full memory details (Layer 3).

    Retrieves complete memory data including:
    - summary, context_summary, content
    - details (JSONB)
    - All metadata

    Request:
        {
            "memory_id": "uuid",
            "version": 3,           // optional (#2043): an earlier version
            "record_access": false  // optional (#2518), default true
        }

    ``record_access`` (default true) records the read in the memory's access
    stats: ``access_count``, the adoption signal ``reference_count`` and
    ``last_used_at``. false reads without them, for a client's own re-read
    that is not an adoption (the web dialog after a refused accept). The
    access check and the response are the same either way.

    Response:
        {
            "memory_id": "uuid",
            "summary": "...",
            "context_summary": "...",
            "content": "...",
            "details": {...},
            "type": "code",
            "importance": 0.8,
            "tags": [...],
            "context": {...},
            "created_at": "2025-11-20T...",
            "client": "web"
        }

    Example:
        POST /api/v1/memory/reference
        Authorization: Bearer <session_token>
    """
    logger.info("reference_request", user_id=user["user_id"], memory_id=str(request.memory_id))

    # There the read is never recorded, whatever the request says, and the answer
    # has the fields to show only.
    on_additional_profile = additional_profile() is not None
    result = await memory_service.reference(
        request.memory_id,
        user_id=user["user_id"],
        version=request.version,
        record_access=request.record_access and not on_additional_profile,
        # #963: a workspace-scoped key reads its own workspace's memories only.
        key_workspace_id=read_workspace(user),
        # None on the default profile: no limit to one context.
        context_id=await read_context(db, user),
    )

    return profile_memory(result) if on_additional_profile else result


@router.post("/recall", response_model=RecallResponse, response_model_exclude_none=True)
async def recall(
    request: RecallRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
    db: AsyncSession = Depends(get_db),
):
    """Search memories with Hybrid Search.

    Issue #1 specification:
    - Semantic Search (OpenAI Embedding) 60%
    - BM25/Full-text (Qdrant) 40%
    - Cohere Reranking (optional)

    ``filters.context_id`` names the context to search. It is resolved for the
    caller first — workspace membership, suspension, the context whitelist,
    private-context ownership and the API key's workspace scope — with the
    uniform ``404`` on any deny, the gate every other UUID-addressed read
    (``/memory/list``, ``/memory/stats``, graph, the MCP ``recall`` tool)
    applies. The search then runs against the context's own workspace.

    Request:
        {
            "query": "認証エラーの解決方法",
            "k": 5,
            "use_rerank": false,
            "filters": {
                "context_id": "<context-uuid>",
                "scope": "persistent",
                "type": "code"
            }
        }

    Example:
        POST /api/v1/memory/recall
        Authorization: Bearer <session_token>
    """
    # #1721 (Directory 1.D): length + keyed hash, never the query text.
    logger.info(
        "recall_request", user_id=user["user_id"], k=request.k, **query_log_fields(request.query)
    )

    # Issue #82: Pass current context ID for context-based collection
    # Issue #146: Pass current workspace ID for workspace-scoped API keys
    # Issue #1036: scope recall to the requested context. The endpoint used to
    # hardcode current_context_id=None (a leftover from #246), but
    # MemoryService.recall() still requires a context, so every recall 500'd.
    # No filter → None (the service guard then rejects it, same as before —
    # see test_recall_no_workspace).
    #
    # The filter value is parsed up front (a non-UUID is a 422, as in /pinned)
    # and resolved through the shared read chokepoint, so the service only
    # ever sees a context this caller may open. The resolved context's
    # workspace is the search / paying workspace, as the MCP handler passes
    # it — never the caller's mutable ``current_workspace_id`` alone.
    raw_context_id = request.filters.get("context_id") if request.filters else None
    context_uuid: UUID | None = None
    context_workspace_id: UUID | None = None
    if raw_context_id is not None:
        try:
            context_uuid = (
                raw_context_id if isinstance(raw_context_id, UUID) else UUID(str(raw_context_id))
            )
        except (ValueError, AttributeError, TypeError) as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"context_id must be a valid UUID: {raw_context_id!r}",
            ) from e
        # Raises the uniform 404 on non-existent context, non-member,
        # suspended member, whitelist miss, private-context non-creator or a
        # workspace-scoped key pointed at another workspace (CWE-639).
        context = await PermissionService(db).resolve_context_for_workspace_read(
            user_id=user["user_id"],
            context_id=context_uuid,
            # Issue #963/#1281 item 2: pure key scope (None unless workspace-scoped key).
            key_workspace_id=user.get("api_key_workspace_id"),
            operation="recall",
            # MemoryService.recall carries the capacity lock (#1941); gating
            # here too would run the check twice on the hot path (#1948).
            capacity=CapacityPolicy.ALLOWED,
        )
        context_workspace_id = context.workspace_id

    # A caller with no current workspace (cleared when it was removed from a
    # workspace or that workspace was deleted) still reaches a context it can
    # open elsewhere: the resolved context's workspace stands in, as the MCP
    # handler derives the workspace from the context. Without a resolved
    # context both stay None and the service guard answers 422 as before.
    current_workspace_id = user.get("current_workspace_id") or context_workspace_id
    try:
        result = await memory_service.recall(
            request,
            user_id=user["user_id"],
            current_context_id=context_uuid,
            current_workspace_id=current_workspace_id,  # Issue #146
            context_workspace_id=context_workspace_id,
            related_index=True,  # #2728: opt-in Sleep related index
            user_facts_lane=True,  # #3014: the context's user facts lane, where on
            # #3245: one Sleep topic bundle, where on, and only for the
            # person's own credential: a bundle shows its author's memories
            # beyond the page (not an agent-bound, delegated or connector key).
            topic_bundles=own_credential(),
        )
    except ValueError as e:
        # Mirror /remember: MemoryService.recall raises ValueError for bad
        # requests (missing context, malformed free-form filters). Map to 422
        # rather than letting it surface as 500.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    # #3004: the same rows oldest first, each dated; relevance (the default)
    # returns the service's response as before.
    if request.order == "date":
        return date_ordered(result)
    return result


@router.post("/pinned", response_model=LoadPinnedResponse)
async def load_pinned(
    request: LoadPinnedRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
):
    """Deterministically load a context's always-delivery memories (Issue #886).

    The deterministic counterpart to ``/recall``: returns the complete,
    unranked, ordered ``delivery_mode='always'`` set for the given context —
    no semantic ranking, no rerank. Items carry L1 + L2 only (summary +
    context_summary); fetch full content via ``/reference``. Bounded by
    ``settings.pinned_load_cap`` (or the request ``cap``); when the pinned set
    exceeds the cap, ``truncated`` is true and ``total_available`` reports the
    real count — never a silent truncation.

    Request:
        {"context_id": "<context-uuid>", "cap": 100}

    Example:
        POST /api/v1/memory/pinned
        Authorization: Bearer <session_token>
    """
    logger.info("load_pinned_request", user_id=user["user_id"], context_id=request.context_id)

    # Parse context_id to a UUID up front: a non-UUID string would otherwise
    # reach `Context.id == <str>` and raise a DB DataError, which the global
    # SQLAlchemyError handler maps to a misleading 503. Reject it as a 422 here.
    context_uuid: UUID | None = None
    if request.context_id is not None:
        try:
            context_uuid = UUID(request.context_id)
        except (ValueError, AttributeError) as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"context_id must be a valid UUID: {request.context_id!r}",
            ) from e

    try:
        return await memory_service.load_pinned(
            user_id=user["user_id"],
            current_context_id=context_uuid,
            current_workspace_id=user.get("current_workspace_id"),
            cap=request.cap,
            # Issue #963/#1281 item 2: pure key scope (None unless workspace-scoped key).
            key_workspace_id=user.get("api_key_workspace_id"),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e


@router.post("/guardrails", response_model=LoadGuardrailsResponse)
async def load_guardrails(
    request: LoadGuardrailsRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
):
    """Deterministically load a context's guardrail set for a client-side hook.

    The REST twin of the MCP ``load_guardrails`` tool and ``/pinned``'s
    sibling: the trusted-tier pinned set (``delivery_mode='always'``) plus the
    memories marked with ``details.tool_trigger``, each list ordered
    ``importance DESC, created_at ASC, id ASC`` and capped on its own
    (``cap`` bounds ``tool_triggered`` only; the pinned list uses
    ``settings.pinned_load_cap``). Plain SQL — no ranking, no rerank. Items are
    L1 (+ L2 on pinned items) and carry the normalized ``tool_trigger`` object
    as data; the server never runs the patterns. The response's ``format`` and
    ``version`` are the shared cache contract documented with the MCP tool.

    Request:
        {"context_id": "<context-uuid>", "cap": 50}

    Example:
        POST /api/v1/memory/guardrails
        Authorization: Bearer <api_key>
    """
    logger.info("load_guardrails_request", user_id=user["user_id"], context_id=request.context_id)

    # Same up-front UUID parse as /pinned: a non-UUID string must be a 422,
    # not a DB DataError mapped to a misleading 503.
    context_uuid: UUID | None = None
    if request.context_id is not None:
        try:
            context_uuid = UUID(request.context_id)
        except (ValueError, AttributeError) as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"context_id must be a valid UUID: {request.context_id!r}",
            ) from e

    try:
        return await memory_service.load_guardrails(
            user_id=user["user_id"],
            current_context_id=context_uuid,
            current_workspace_id=user.get("current_workspace_id"),
            cap=request.cap,
            # Issue #963/#1281 item 2: pure key scope (None unless workspace-scoped key).
            key_workspace_id=user.get("api_key_workspace_id"),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e


GUARDRAIL_DIGEST_TARGETS = ("export", "instructions")
GUARDRAIL_DIGEST_VERSION_HEADER = "X-Kagura-Guardrails-Tool-Triggered-Version"


@router.get(
    "/guardrails/digest",
    response_class=PlainTextResponse,
    responses={200: {"content": {"text/markdown": {}, "text/plain": {}}}},
)
async def guardrail_digest(
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
    context_id: str = Query(..., description="Context UUID whose tool guardrails to render"),
    target: str = Query(
        "export",
        description=(
            "export (default): the AGENTS.md block as text/markdown; "
            "instructions: the exact MCP server instructions this credential would receive"
        ),
    ),
    profile: str | None = Query(
        None,
        description="target=instructions only: the MCP URL's profile value (full | core | google | microsoft | muse | write)",
    ),
    tools: str | None = Query(
        None, description="target=instructions only: the MCP URL's tools allowlist"
    ),
    add_tools: str | None = Query(
        None,
        description="target=instructions only: the MCP URL's add_tools (names added to profile)",
    ),
) -> PlainTextResponse:
    """Render a context's tool guardrails for clients without tool hooks (#1621).

    The export target is the block a Codex cloud setup script (or any
    always-loaded-file recipe) writes into ``AGENTS.md``:

        <!-- kagura-memory:guardrails begin context=<uuid> tool_triggered_version=<hash> -->
        - (<id8>) <summary>
        <!-- kagura-memory:guardrails end -->

    The instructions target previews the MCP ``instructions`` string lane (a)
    would serve this credential for this context — ``profile`` / ``tools`` /
    ``add_tools`` reproduce the URL's tool view so the truncation suffix names the same tool.
    Same trusted-only read and binding filter as ``load_guardrails``, same
    uniform ``404`` on a denied, unknown or other-workspace context; an
    external-tier or unmarked context is a ``200`` with an empty body
    (``export``) or the base text (``instructions``). With
    ``mcp_guardrail_digest_enabled`` off the preview is the base text for
    every context — exactly what lane (a) serves then. Never cached
    (``private, no-store``); the body is editor-authored text, so it is served
    with ``nosniff``. Contract: MCP Tools › Server instructions.

    Example:
        GET /api/v1/memory/guardrails/digest?context_id=<uuid>
        Authorization: Bearer <api_key>
    """
    from config.settings import get_settings
    from mcp_server.tools._google_profile import GOOGLE_INSTRUCTIONS_BASE
    from mcp_server.tools._profiles import is_google_view
    from mcp_server.transport import (
        USER_FACTS_TYPING,
        USER_FACTS_TYPING_SENTENCE,
        instructions_howto,
    )
    from services.guardrail_digest import (
        EXPORT_CAPS,
        INSTRUCTIONS_CAPS,
        fetch_entries,
        render_export_block,
        render_instructions,
        tool_view_names,
    )

    try:
        context_uuid = UUID(context_id)
    except (ValueError, AttributeError) as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"context_id must be a valid UUID: {context_id!r}",
        ) from e
    if target not in GUARDRAIL_DIGEST_TARGETS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"target must be one of {', '.join(GUARDRAIL_DIGEST_TARGETS)}: {target!r}",
        )

    logger.info("guardrail_digest_request", user_id=user["user_id"], context_id=context_id)

    limit = EXPORT_CAPS.entries if target == "export" else INSTRUCTIONS_CAPS.entries
    entries = await fetch_entries(
        db,
        user_id=user["user_id"],
        context_id=context_uuid,
        # Issue #963/#1281 item 2: pure key scope (None unless workspace-scoped key).
        key_workspace_id=user.get("api_key_workspace_id"),
        limit=limit,
    )
    if entries is None:
        raise NotFoundException("Context", str(context_uuid))

    if target == "export":
        body = render_export_block(entries)
        media_type = "text/markdown"
    else:
        # Rebuild the MCP URL's query the way a URL carries it (percent-
        # encoded) so a ``&`` or ``=`` inside a value stays inside that value
        # and cannot smuggle a second parameter into the tool view.
        query = urlencode(
            {
                k: v
                for k, v in (("profile", profile), ("tools", tools), ("add_tools", add_tools))
                if v
            }
        )
        # #3107: the write view's head names only its four tools.
        howto = instructions_howto(query)
        if is_google_view(query):
            # #2773: the google view serves its base text and never a digest,
            # whether lane (a) is on or off (``build_instructions`` decides the
            # view first, too).
            body = GOOGLE_INSTRUCTIONS_BASE
        elif not get_settings().mcp_guardrail_digest_enabled:
            # Lane (a) is switched off: ``build_instructions`` serves the base
            # text to every caller, so the preview is that text — the read
            # above still decides the uniform 404 and the version header.
            body = f"{howto} {USER_FACTS_TYPING}"
        else:
            # #3068: the digest is built on the how-to and the typing text
            # follows it when it fits (#3088: else the typing sentence alone),
            # as ``build_instructions`` serves it.
            body = render_instructions(
                f"{howto} {USER_FACTS_TYPING}",
                entries,
                tool_names=tool_view_names(query),
                head=howto,
                tail=USER_FACTS_TYPING,
                short_tail=USER_FACTS_TYPING_SENTENCE,
            )
        media_type = "text/plain"

    return PlainTextResponse(
        body,
        media_type=media_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            GUARDRAIL_DIGEST_VERSION_HEADER: entries.tool_triggered_version,
        },
    )


@router.patch("/{memory_id}", response_model=ReferenceResponse)
async def patch_memory(
    memory_id: UUID,
    request: PatchMemoryRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
):
    """Partial update of a memory by UUID (Issue #439).

    Accepts any subset of ``summary``/``content``/``type``/``importance``/
    ``tags``/``details``. Omitted fields preserve their current value;
    ``tags`` follows replace-all semantics. ``add_tags`` / ``remove_tags``
    edit the stored list instead (removals first, then each new tag appended
    once; the 100-tag cap applies to the result, the 64-character cap to the
    added tags) and ``details_patch`` merges
    into the stored details (a ``null`` value deletes the key) (#2585); not
    together with ``tags`` / ``details``. ``expected_version`` (#2043)
    makes the patch conditional on the memory's current version.
    ``accept_supersede_candidate`` / ``dismiss_supersede_candidate`` (#2600)
    accept or reject the memory's current supersede suggestion as
    ``update_memory`` does: the accept writes the declared ``supersedes``
    edge under the memory's author and takes no field edits; a dismissal may
    share the patch with them.

    Status codes:
        200: Updated successfully. Body is the full ``ReferenceResponse``.
        403: An accept whose memories stopped being the caller's own (or
             live) between resolving the suggestion and writing the edge
             (#2313's final check); nothing was written.
        404: Memory does not exist OR the caller lacks access (existence
             is intentionally not leaked).
        409: ``expected_version`` is not the memory's current version
             (``details.reason`` = ``version_conflict``, ``details.
             current_version``); nothing was written (#2043). Or an accept
             met a different declared edge on the pair (``details.reason`` =
             ``edge_exists``, ``details.existing_edge``); nothing was written.
             Or an accept whose candidate another live memory already
             supersedes (#3210, ``details.reason`` = ``target_superseded``,
             ``details.target_superseded_by`` when the caller may see that
             memory): a second superseder would leave two current versions,
             so nothing was written; link the two with ``POST /graph/edges``
             or dismiss the suggestion. When this memory itself heads that
             chain, ``details.already_current`` is true instead of a
             ``target_superseded_by``: it already replaces the candidate, so
             dismiss the suggestion. ``supersede_target_busy`` (with
             ``Retry-After``): another request holds the candidate; resend.
        410: Memory was soft-deleted; the tombstone exists but the resource
             is gone. Distinguishing 410 from 404 lets clients stop retrying.
        422: Request body validation failed (empty patch, importance out of
             range, summary < 10 chars, ``tags`` with ``add_tags``, an added
             tag over 64 chars, a result over 100 tags, an invalid reserved
             ``details`` key, an accept with a field edit or with a
             dismissal, etc.). Also an accept the server refuses: no live
             suggestion, a memory that is not the caller's own, or a
             candidate written after the memory carrying it.
        429: The patched memory's post-patch size exceeds ``MAX_CONTENT_SIZE``
             (1MB) — same envelope as ``remember`` / ``update_memory``.

    Permission: same envelope as ``forget`` — ``PermissionService.
    can_access_memory`` with write access (workspace member for shared,
    creator for private, and the member role or higher on the memory's
    workspace: a workspace viewer gets the 404).

    Embedding regeneration: triggered only when ``summary`` or ``content``
    changes. Runs on the same async-task pipeline as the ``remember`` path
    (``process_pending_embedding``); this PATCH does not block on embedding
    completion. Neural edges anchored on this memory are invalidated when
    re-embed fires.

    Example:
        PATCH /api/v1/memory/550e8400-e29b-41d4-a716-446655440000
        Authorization: Bearer <session_token>
        Content-Type: application/json

        {"importance": 0.9, "tags": ["python", "auth"]}
    """
    logger.info(
        "patch_memory_request",
        user_id=user["user_id"],
        memory_id=str(memory_id),
        fields=sorted(request.model_fields_set),
    )

    try:
        return await memory_service.patch_memory(
            memory_id=memory_id,
            request=request,
            user_id=user["user_id"],
            key_workspace_id=user.get("api_key_workspace_id"),  # #963
        )
    except ValueError as e:
        # MemoryService raises ValueError as its "bad request" signal (e.g. a
        # PATCH flipping type to "time" without a valid details.trigger). Map it
        # to 422 — same as the remember route — rather than an unhandled 500.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e


@router.get("/{memory_id}/revisions", response_model=MemoryRevisionsResponse)
async def list_memory_revisions(
    memory_id: UUID,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(pattern=r"^[0-9]{1,18}$")] = None,
):
    """A memory's revision log, newest first (#2043).

    One item per write event — ``created``, ``updated`` (with the fields it
    changed), ``forgotten``, ``restored`` — with the version after it. Read
    an earlier version's text with ``POST /reference`` and ``version``.

    Status codes:
        200: A page; ``next_cursor`` (with ``has_more``) continues it.
        404: No such memory, the caller lacks access, or it was forgotten
             (the same answer as ``reference``).
        422: ``limit`` outside 1-100 or a malformed ``cursor``.

    Permission: the same as ``reference`` (``PermissionService.
    can_access_memory``). No member identity is returned: ``by_you`` marks
    the caller's own events, and only those carry ``agent_id`` /
    ``session_id``.
    """
    return await memory_service.list_revisions(
        memory_id,
        user_id=user["user_id"],
        before_id=int(cursor) if cursor else None,
        limit=limit,
        key_workspace_id=user.get("api_key_workspace_id"),  # #963
    )


@router.post("/forget", response_model=ForgetResponse)
async def forget(
    request: ForgetRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
):
    """Delete memory.

    Request:
        {
            "memory_id": "uuid"
        }

    Response:
        {
            "status": "success",
            "deleted_count": 1,
            "memory_ids": ["uuid"]
        }

    Status codes:
        422: ``query`` without ``memory_id``. Forgetting by query searches
             one context, and this endpoint takes no ``context_id``.

    A forgotten memory comes back with ``POST /api/v1/memory/{memory_id}/restore``
    until the cleanup purge (default 30 days), without its graph edges.

    Example:
        POST /api/v1/memory/forget
        Authorization: Bearer <session_token>
    """
    logger.info("forget_request", user_id=user["user_id"], memory_id=str(request.memory_id))

    if request.memory_id is None and request.query:
        raise ValidationError(
            "Forgetting by query needs a context_id, which this endpoint does not "
            "take. Delete by memory_id here, or use POST /api/v1/memory/forget-bulk "
            "with a context_id and filters.",
            field="query",
        )

    # Issue #82: Pass current context ID for context-based collection
    # Issue #246: current_context_id removed - use None
    result = await memory_service.forget(
        request,
        user_id=user["user_id"],
        current_context_id=None,  # Issue #246: current_context_id removed
        # Issue #963/#1281 item 2: pure key scope — a memory_id of another
        # workspace is not deleted (deleted_count=0).
        key_workspace_id=user.get("api_key_workspace_id"),
        current_workspace_id=user.get("current_workspace_id"),
    )

    return result


@router.post("/{memory_id}/restore", response_model=RestoreMemoryResponse)
async def restore_memory(
    memory_id: UUID,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
):
    """Bring back one memory ``/forget`` deleted (#3216).

    Until the cleanup purge removes the row (default 30 days). Only the
    tombstone a caller's forget left comes back; a memory merged by Sleep,
    removed by a rollback, a cleanup, an erasure or a connector is refused.
    The memory counts against the plan again and is searchable once it is
    re-embedded. The graph edges the delete removed do not come back (an
    older memory it superseded is visible beside it again; ``note`` says so).

    Response:
        {
            "status": "success",
            "restored": true,
            "memory_id": "uuid",
            "context_id": "uuid",
            "version": 2,
            "embedding_status": "pending",
            "edges_restored": false,
            "note": "..."
        }

    Status codes:
        200: Restored, or ``restored: false`` when the memory was not deleted.
        403: A tool guardrail, and the caller is below context editor.
        404: No such memory, or the caller may not change it.
        409: The memory may not be restored; ``details.reason`` is one of
             ``merged_by_sleep``, ``resource_row``, ``author_erased``,
             ``rolled_back``, ``replaced``, ``turn_not_private``,
             ``not_forgotten``.
        422: A tool guardrail restored with an agent credential.
        429: The plan's memory limit (or stored-turn limit) is reached.

    Permission: what ``/forget`` needs plus a write: write access to the
    memory and its context (workspace member, agent binding, private
    context rules); a guardrail needs context editor.
    """
    logger.info("restore_memory_request", user_id=user["user_id"], memory_id=str(memory_id))
    try:
        return await memory_service.restore_forgotten(
            memory_id,
            user["user_id"],
            key_workspace_id=user.get("api_key_workspace_id"),  # #963
        )
    except QuotaExceededError as e:
        if is_memory_cap(e):
            # #3022: as remember's refusal, read after the rollback.
            db = memory_service.db
            await db.rollback()
            fields = await memory_cap_fields(db, e, user_id=user["user_id"])
            e.details.update(fields)
            e.message = refusal_message(e.message, fields.get("never_delivered_count"))
            e.args = (e.message,)
        raise
    except ValueError as e:
        # An agent credential restoring a tool guardrail (guardrails are
        # authored with a user credential): the service's bad-request signal.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e


@router.post("/forget-bulk", response_model=ForgetBulkResponse)
async def forget_bulk(
    request: ForgetBulkRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
) -> ForgetBulkResponse:
    """Delete every memory in one context that matches the filters (#1941).

    Filters combine with AND: ``created_before`` (exclusive),
    ``created_after`` (inclusive), ``type``, ``tags`` (any of). At least one
    filter or ``all: true`` is required. ``dry_run`` defaults to ``true`` and
    returns ``matched``; with ``dry_run: false`` the matches are deleted the
    way ``/forget`` deletes one memory (soft delete, search point and graph
    edges removed) and ``deleted`` is returned. One request deletes at most
    2,000 memories; ``remaining: true`` means more match — repeat the request
    with ``cursor`` set to the returned ``next_cursor``.

    Permissions are ``/forget``'s: write access to the context (uniform 404
    otherwise; 403 for a workspace viewer, who can read it), then the
    per-memory delete check — a memory the caller may not delete is skipped
    and not counted. Allowed while the workspace is over its Free capacity:
    deleting is how it gets back under the cap.
    """
    logger.info(
        "forget_bulk_request",
        user_id=user["user_id"],
        context_id=str(request.context_id),
        dry_run=request.dry_run,
    )
    count, remaining, next_after = await memory_service.forget_bulk(
        user["user_id"],
        context_id=request.context_id,
        created_before=request.created_before,
        created_after=request.created_after,
        memory_type=request.type,
        tags=request.tags or None,
        dry_run=request.dry_run,
        key_workspace_id=user.get("api_key_workspace_id"),
        after=(
            decode_forget_bulk_cursor(request.cursor)
            if request.cursor and not request.dry_run
            else None
        ),
    )
    if request.dry_run:
        return ForgetBulkResponse(dry_run=True, matched=count)
    return ForgetBulkResponse(
        dry_run=False,
        deleted=count,
        remaining=remaining,
        next_cursor=encode_forget_bulk_cursor(*next_after) if next_after else None,
    )


@router.post("/explore", response_model=ExploreResponse)
async def explore(
    request: ExploreRequest,
    user: APIKeyOrSessionUser,
    memory_service: MemoryServiceDep,
):
    """Explore related memories via graph traversal.

    Neural Memory graph exploration using Activation Spreading.

    Request:
        {
            "memory_id": "uuid",
            "depth": 2,
            "relation_types": ["neural_association"],
            "min_weight": 0.5
        }

    Response:
        {
            "seed_memory": {...},
            "related_memories": [
                {
                    "memory_id": "uuid2",
                    "summary": "...",
                    "activation": 0.85,
                    "hop": 1,
                    "weight": 0.92,
                    "path": ["uuid", "uuid2"]
                }
            ],
            "metadata": {
                "total_activated": 15,
                "returned": 10
            }
        }

    Example:
        POST /api/v1/memory/explore
        Authorization: Bearer <session_token>
    """
    logger.info(
        "explore_request",
        user_id=user["user_id"],
        memory_id=str(request.memory_id),
        depth=request.depth,
    )

    result = await memory_service.explore(
        request,
        user_id=user["user_id"],
        key_workspace_id=user.get("api_key_workspace_id"),  # #963
    )

    return result


# ============================================================================
# Stats & List Endpoints (Issue #43)
# ============================================================================


class MemoryListItemLocation(BaseModel):
    """WHERE-axis coordinates of a list item (#1334), sourced from the
    ``location_lat`` / ``location_lon`` generated columns."""

    lat: float
    lon: float


class MemoryListItem(BaseModel):
    """Memory list item."""

    id: str
    summary: str
    type: str
    scope: str
    importance: float
    created_at: str
    updated_at: str
    location: MemoryListItemLocation | None = None
    # #2330: when the fact held (details.observed_at: a date or a UTC datetime).
    observed_at: str | None = None
    # #3376: the event's own days (details.event_start / event_end).
    event_start: str | None = Field(
        default=None,
        description="The day the event began (`YYYY-MM-DD`); null for a memory without event dates.",
    )
    event_end: str | None = Field(
        default=None,
        description="The day the event ended (`YYYY-MM-DD`), equal to `event_start` for a "
        "one-day event; null for a memory without event dates.",
    )
    # #3346
    source_ref: str = Field(
        default="unknown",
        description="Opaque reference of the client that created the memory (`msrc_…`), or "
        "`unknown`. Edits do not change it.",
    )
    # #3376
    tags: list[str] = Field(
        default_factory=list, description="The memory's tags as stored; empty when it has none."
    )
    context_id: str | None = Field(
        default=None,
        description="The context the memory belongs to; null for a memory without one.",
    )
    delivery_mode: str = Field(
        default=DELIVERY_MODE_ON_RECALL,
        description="`always` (pinned), `on_recall` or `on_trigger`.",
    )
    measurement_count: int | None = Field(
        default=None,
        description="How many measurements are stored with the memory. Present only when "
        "there are any: never `0` or `null`.",
    )

    # No return annotation: an annotated one would replace the model's
    # serialization schema (and so the OpenAPI document) with that type.
    @model_serializer(mode="wrap")
    def _omit_absent_measurement_count(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if isinstance(data, dict) and data.get("measurement_count") is None:
            data.pop("measurement_count", None)
        return data


class MemoryListResponse(BaseModel):
    """Memory list response."""

    memories: list[MemoryListItem]
    total: int
    has_more: bool


@router.get("/stats", response_model=MemoryStatsResponse)
async def get_memory_stats(
    user: APIKeyOrSessionUser,
    context_id: UUID | None = Query(
        None, description="Optional context ID (defaults to current context)"
    ),
    memory_service: MemoryService = Depends(get_memory_service),
    db: AsyncSession = Depends(get_db),
):
    """Get memory statistics for the authenticated user's context.

    Issue #82: Now context-scoped - returns stats for specified or current context.

    Args:
        user: Authenticated user
        context_id: Optional context ID (defaults to current context)
        memory_service: Memory service instance

    Returns:
        Memory statistics for specified or current context including counts, types, and storage
    """
    # Extract user_id (supports both new and legacy session formats)
    if isinstance(user, dict):
        user_id = user.get("user_id") or user.get("sub")
    else:
        user_id = getattr(user, "user_id", None) or getattr(user, "sub", None)

    if not user_id:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user_id not found in authentication context",
        )

    # Single Collection Migration: Extract workspace_id and context_id
    target_context_id = context_id if context_id else None
    target_workspace_id = None
    is_shared = False

    if target_context_id:
        from models.auth import Workspace

        # SECURITY (#1011 / #383): resolve through the workspace-read chokepoint
        # so a cross-workspace probe yields a uniform 404 (context_not_found)
        # instead of a 403 that confirms the context exists in another workspace
        # (CWE-639 / OWASP A01). Mirrors GET /memory/list below and the graph
        # routes; a member of the context's OWNING workspace can read its stats
        # regardless of which workspace is currently active.
        context = await PermissionService(db).resolve_context_for_workspace_read(
            user_id=user_id,
            context_id=target_context_id,
            key_workspace_id=user.get("api_key_workspace_id"),
            capacity=CapacityPolicy.ALLOWED,  # stats: metadata, kept usable under the lock
        )
        target_workspace_id = str(context.workspace_id)

        # Workspace owner sees all memories (treated as shared); otherwise a
        # non-private (shared) context is visible to every member. Anchored to
        # the context's OWNING workspace, not the caller's current workspace.
        workspace_result = await db.execute(
            select(Workspace).where(Workspace.id == context.workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()
        is_workspace_owner = bool(workspace and workspace.owner_user_id == user_id)
        is_shared = is_workspace_owner or not context.is_private
        logger.info(
            f"Context privacy check: context_id={target_context_id}, "
            f"is_private={context.is_private}, is_workspace_owner={is_workspace_owner}, "
            f"is_shared={is_shared}"
        )

    # Call service layer (24h window for REST API)
    result = await memory_service.get_stats(
        user_id=user_id,
        workspace_id=target_workspace_id,
        context_id=str(target_context_id) if target_context_id else None,
        include_details=True,
        time_window_hours=24,
        is_shared_context=is_shared,
        key_workspace_id=user.get("api_key_workspace_id"),
    )

    logger.info("memory_stats_retrieved", user_id=user_id, total=result.total_count)

    return result


def _list_q_pattern(q: str | None) -> tuple[str | None, str | None]:
    """Normalize the ``q`` substring filter into (normalized, LIKE pattern).

    Strips surrounding whitespace and treats empty / whitespace-only values as
    "no filter", so a caller bound to an empty input box doesn't pin results to
    rows whose summary literally contains spaces.

    SQL LIKE wildcards in the user's input are escaped so a literal ``%`` or
    ``_`` matches as a character: without it ``q="50%"`` matches every summary
    containing "50" followed by anything, and ``q="_"`` matches every
    single-character row. Backslash is escaped first, or it would double-escape
    the escape character itself.

    Returns:
        ``(normalized, pattern)``. ``normalized`` is for logging (presence and
        length only — search strings can carry PII); ``pattern`` goes to
        ``Memory.summary.ilike()`` with a single backslash as the ``escape``
        character, matching what this function inserts. Both are ``None`` when
        there is no filter.
    """
    normalized = (q or "").strip() or None
    if not normalized:
        return None, None
    escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return normalized, f"%{escaped}%"


def _list_tags(tags: list[str] | None) -> list[str] | None:
    """Normalize the tag filter (#618) to the write-path caps.

    Drops blank / over-length (>64 char) entries, de-dups order-preserving, and
    caps at 100 tags, so an oversized query string can never reach the DB. An
    all-blank list collapses to ``None`` — a stray ``?tags=`` must not pin
    results to the empty set.
    """
    if not tags:
        return None
    cleaned = list(dict.fromkeys(s for t in tags if (s := t.strip()) and len(s) <= 64))[:100]
    return cleaned or None


def _list_tag_filter(tags_normalized: list[str] | None, tags_match: str) -> Any | None:
    """ANY (#618, PG ``&&`` overlap) or ALL (#830, PG ``@>`` contains) tag match.

    NULL-tags rows never match either operator, so they are excluded in both
    modes.
    """
    if tags_normalized is None:
        return None
    if tags_match == "all":
        return Memory.tags.contains(tags_normalized)
    return Memory.tags.overlap(tags_normalized)


def _list_tag_groups(tag_groups: Any) -> list[list[str]]:
    """The groups of the ``tag_groups`` parameter, ``[]`` when it was not sent.

    Raises:
        ValidationError: 422 for a value ``utils.tag_groups`` refuses, or one
            sent beside ``tags`` or ``tags_match``.
    """
    if not isinstance(tag_groups, TagGroupsParam):
        return []
    try:
        return tag_groups.parse() or []
    except ValueError as e:
        raise ValidationError(str(e), field="tag_groups") from e


def _list_window_filters(trigger_from: str | None, trigger_until: str | None) -> list[Any]:
    """Time Memory (#877) window-overlap predicates.

    A stored window [trigger_from, trigger_until] overlaps the query window
    [qfrom, quntil] iff ``trigger_from <= quntil AND trigger_until >= qfrom``.
    The columns are TEXT fixed-width ISO, so string comparison IS chronological
    comparison — but only if the caller's bounds are the same fixed-width form.
    ``parse_query_bound`` re-normalizes them (and resolves the ``now``
    shortcut); a malformed bound is a 422, not silently wrong results.

    ``isinstance(str)`` rather than ``is not None`` skips the unset ``Query()``
    FieldInfo sentinel that direct-call unit tests pass.

    Raises:
        HTTPException: 422 when a bound is not a parseable window bound.
    """
    from utils.time_trigger import TriggerValidationError, parse_query_bound

    try:
        qfrom = parse_query_bound(trigger_from) if isinstance(trigger_from, str) else None
        quntil = parse_query_bound(trigger_until) if isinstance(trigger_until, str) else None
    except TriggerValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    filters: list[Any] = []
    if qfrom is not None:
        filters.append(Memory.trigger_until >= qfrom)
    if quntil is not None:
        filters.append(Memory.trigger_from <= quntil)
    return filters


def _list_geo_filters(
    lat_min: float | None,
    lat_max: float | None,
    lon_min: float | None,
    lon_max: float | None,
) -> list[Any]:
    """WHERE-axis bbox predicates (#1334). Bounds may be one-sided.

    ``isinstance`` rather than ``is not None`` skips the unset ``Query()``
    FieldInfo sentinel that direct-call unit tests pass.
    """
    filters: list[Any] = []
    if isinstance(lat_min, int | float):
        filters.append(Memory.location_lat >= lat_min)
    if isinstance(lat_max, int | float):
        filters.append(Memory.location_lat <= lat_max)

    lon_lo = lon_min if isinstance(lon_min, int | float) else None
    lon_hi = lon_max if isinstance(lon_max, int | float) else None
    if lon_lo is not None and lon_hi is not None and lon_lo > lon_hi:
        # Antimeridian-crossing box (map viewport panned across ±180°): the
        # wrapped range is the union of the two edge ranges, same two-ranges-ORed
        # convention as utils.geo_location.bbox_lon_ranges (#1331). Without this
        # branch the AND of the two bounds is unsatisfiable and a valid viewport
        # silently returns empty.
        filters.append(or_(Memory.location_lon >= lon_lo, Memory.location_lon <= lon_hi))
    else:
        if lon_lo is not None:
            filters.append(Memory.location_lon >= lon_lo)
        if lon_hi is not None:
            filters.append(Memory.location_lon <= lon_hi)

    if filters:
        # Pair-completeness: a bbox-filtered result must contain only plottable
        # rows. A half-populated pair (raw-SQL writer artifact where the e69
        # regex guard NULLed one coordinate) would match a one-sided bound yet
        # serialize location=None — require both columns so filter and
        # serialization semantics agree (mirrors services/geo_memory.py's
        # explicit IS NOT NULL; it also keeps the query eligible for the partial
        # index, whose predicate covers lat and deleted_at only).
        filters.append(Memory.location_lat.is_not(None))
        filters.append(Memory.location_lon.is_not(None))
    return filters


def _list_date_filters(
    created_after: Any,
    created_before: Any,
    observed_after: Any,
    observed_before: Any,
    event_after: Any,
    event_before: Any,
) -> list[Any]:
    """The date bounds of the list (#3376), compiled by the MCP list's rule.

    ``compile_memory_filters`` is the one place the rule lives: a lower bound
    is inclusive, an upper bound exclusive; ``created_*`` takes ISO 8601 (naive
    is UTC); an ``observed_*`` date is the start of that day, UTC, and a memory
    without an event time never matches; ``event_*`` keeps the memories whose
    ``event_start``..``event_end`` overlaps the window, never one without event
    dates. Only a string is a bound: a direct call that omits one passes the
    ``Query`` default object.

    Raises:
        ValidationError: 422 when a bound is not a date the rule accepts.
    """
    given = {
        name: value
        for name, value in (
            ("created_after", created_after),
            ("created_before", created_before),
            ("observed_after", observed_after),
            ("observed_before", observed_before),
            ("event_after", event_after),
            ("event_before", event_before),
        )
        if isinstance(value, str)
    }
    if not given:
        return []
    try:
        return list(compile_memory_filters(given))
    except DateArgumentError as e:
        raise ValidationError(str(e), field=e.argument.removeprefix("filters.")) from e


# order_by -> (column, the direction when none is given). #3380
_LIST_ORDER: dict[str, tuple[Any, str]] = {
    "created_at": (Memory.created_at, "desc"),
    "trigger_from": (Memory.trigger_from, "asc"),
    "event_start": (Memory.event_start, "desc"),
}


def _list_order(order_by: Any, direction: Any) -> tuple[Any, Any]:
    """The list's order (#3380): the key in its direction, then the id the same way.

    ``direction`` applies to every key; left out, each keeps its own. A memory
    without the key comes last in both directions, as in the MCP list;
    ascending ``trigger_from`` needs no clause for that (Postgres sorts NULLs
    last on ASC). Only a string is a choice: a direct call that omits one passes
    the ``Query`` default object.
    """
    key = order_by if isinstance(order_by, str) and order_by in _LIST_ORDER else "created_at"
    column, default = _LIST_ORDER[key]
    chosen = direction if isinstance(direction, str) and direction in DIRECTIONS else default
    nulls_last = key == "event_start" or (key == "trigger_from" and chosen == "desc")
    return listing_order(column, chosen, nulls_last=nulls_last)


async def _emit_list_all_rows(
    memories: list[Memory], *, user_id: str, extra: dict[str, Any] | None
) -> None:
    """The access-event rows of the REST list without ``context_id`` (#3165).

    The page spans every context the caller reaches, private ones and other
    workspaces included, so one row with the page's count would tell the
    readers of one workspace about all of them. Instead each context of the
    page gets its own row, with its share of the page and ``extra``, in its
    own workspace (one write per workspace), so each row falls under its own
    context's visibility rule, as a cross-context recall's rows do. An empty
    page names no context: one row in the caller's scope (D5), without a
    count or ``extra``, which would describe every context reached.
    """
    from services.memory_access_event_writer import ContextRow, emit_read_success

    lane = "memory_list_all"
    if not memories:
        await emit_read_success(
            "list",
            workspace_id=None,
            user_id=user_id,
            context_id=None,
            result_count=None,
            lane=lane,
            attribute_to_caller=True,
        )
        return
    # Page order: the first context seen in each workspace leads its write.
    places: dict[UUID, dict[UUID | None, int]] = {}
    for memory in memories:
        contexts = places.setdefault(memory.workspace_id, {})
        contexts[memory.context_id] = contexts.get(memory.context_id, 0) + 1
    metadata = {"lane": lane, **(extra or {})}
    for workspace_id, contexts in places.items():
        (first_id, first_count), *others = contexts.items()
        await emit_read_success(
            "list",
            workspace_id=workspace_id,
            user_id=user_id,
            context_id=first_id,
            result_count=first_count,
            lane=lane,
            extra=extra,
            more_contexts=tuple(
                ContextRow(context_id=cid, result_count=n, event_metadata=dict(metadata))
                for cid, n in others
            ),
        )


def _list_memory_item(m: Memory, measurement_count: int = 0) -> MemoryListItem:
    """Serialize one row for the list response.

    ``created_at`` / ``updated_at`` are stored naive UTC (DateTime without
    ``timezone=True``), so the serialized form is tagged ``Z`` — JS clients
    parse naive ISO as local time and would render JST-shifted timestamps.
    ``updated_at`` is nullable (set explicitly by edit paths; #1317 removed the
    column's ``onupdate``), so fresh rows fall back to ``created_at`` — the
    frontend renders both as the row "updated" timestamp.

    ``location`` (#1334) surfaces the generated columns so the UI can plot pins.
    A half-populated pair serializes as ``None`` rather than a partial point.
    ``observed_at`` (#2330) is the details form (the writer's precision).
    ``event_start`` / ``event_end`` (#3376) are the event's own days as the MCP
    list shows them: the end is the start when only a start is stored.

    ``tags``, ``context_id`` and ``delivery_mode`` (#3376) are the stored values,
    ``tags`` empty for NULL. ``measurement_count`` is set only when positive, so
    the key is absent from the reply otherwise.
    """
    return MemoryListItem(
        id=str(m.id),
        summary=m.summary,
        type=m.type,
        scope=m.scope,
        importance=m.importance,
        created_at=to_utc_iso(m.created_at) or "",
        updated_at=to_utc_iso(m.updated_at or m.created_at) or "",
        location=(
            MemoryListItemLocation(lat=m.location_lat, lon=m.location_lon)
            if m.location_lat is not None and m.location_lon is not None
            else None
        ),
        observed_at=observed_at_from_details(m.details),
        **event_row_kwargs(m.details),
        source_ref=public_source_ref(m.source_ref),
        tags=list(m.tags or []),
        context_id=str(m.context_id) if m.context_id is not None else None,
        delivery_mode=m.delivery_mode,
        measurement_count=measurement_count if measurement_count > 0 else None,
    )


@router.get("/list", response_model=MemoryListResponse)
async def list_memories(
    user: APIKeyOrSessionUser,
    db: AsyncSession = Depends(get_db),
    scope: str | None = Query(None, pattern="^(working|persistent)$"),
    type: str | None = Query(None),
    context_id: UUID | None = Query(
        None, description="Optional context ID to scope results to a single context"
    ),
    q: str | None = Query(
        None,
        max_length=200,
        description="Optional case-insensitive substring filter on memory.summary. "
        "Whitespace-only values are treated as None.",
    ),
    tags: list[str] | None = Query(
        None,
        description="Filter to memories having ANY of these tags (exact match). "
        "Repeat the param to pass several: ?tags=a&tags=b. Combined with other "
        "filters (e.g. q) by AND. Blank / whitespace-only entries are ignored.",
    ),
    tags_match: str = Query(
        "any",
        pattern="^(any|all)$",
        description="How to combine `tags`: `any` (default — memory has at least "
        "one of the tags, PG array overlap; preserves #618 behavior) or `all` "
        "(memory holds every given tag, PG array contains — #830 drill-down).",
    ),
    tag_groups: TagGroupsParam = Depends(tag_groups_param),
    trigger_from: str | None = Query(
        None,
        description="Time Memory (#877) window lower bound (naive ISO, e.g. "
        "2026-07-01T00:00:00). Selects type='time' memories whose stored "
        "[trigger_from, trigger_until] window overlaps the query window. "
        "Pass 'now' here to get upcoming items.",
    ),
    trigger_until: str | None = Query(
        None,
        description="Time Memory (#877) window upper bound (naive ISO). Omit for "
        "an open-ended (future) window.",
    ),
    lat_min: float | None = Query(
        None,
        ge=-90,
        le=90,
        description="WHERE-axis (#1334) bbox lower latitude bound (degrees). "
        "Any bbox bound restricts results to memories with a complete "
        "location (generated columns from details.location); bounds may be "
        "one-sided.",
    ),
    lat_max: float | None = Query(None, ge=-90, le=90, description="Bbox upper latitude bound."),
    lon_min: float | None = Query(
        None,
        ge=-180,
        le=180,
        description="Bbox lower longitude bound. lon_min > lon_max selects the "
        "antimeridian-crossing (±180°) box: lon >= lon_min OR lon <= lon_max.",
    ),
    lon_max: float | None = Query(
        None,
        ge=-180,
        le=180,
        description="Bbox upper longitude bound (see lon_min for the antimeridian-crossing form).",
    ),
    order_by: str = Query(
        "created_at",
        pattern="^(created_at|trigger_from|event_start)$",
        description="Sort key: `created_at` (default, newest first), `trigger_from` "
        "(soonest first; Time Memory, #877) or `event_start` (the day the event began, "
        "newest first; memories without an event date last in both directions).",
    ),
    direction: str | None = Query(
        None,
        pattern="^(asc|desc)$",
        description="Sort direction. Default: `desc` for `created_at` and `event_start`, "
        "`asc` for `trigger_from`. The id breaks ties in the same direction.",
    ),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    never_delivered: bool = Query(
        False,
        description="#3022: only your own memories of this context that were never "
        f"delivered: older than {NEVER_DELIVERED_AGE_DAYS} days, content never "
        "returned by a search or read, no earlier use. Leaves out pinned, time and "
        "tool-guardrail memories, rows indexed from a connected source, rows with an "
        "exempt tag, every memory of a public context and a memory that superseded "
        "another. Needs context_id. ANDs with the other filters; `total` is the count.",
    ),
    include_turns: bool = Query(False, description="Also list stored conversation turns."),
    source_ref: str | None = Query(
        None,
        pattern=SOURCE_REF_FILTER_PATTERN,
        description="Only memories created by this client: a memory's `source_ref`, or "
        "`unknown` for memories without a recorded one. ANDs with the other filters and "
        "grants nothing; `total` is the count.",
    ),
    # #3376. Strings: a ``datetime`` parameter would read digits alone as a Unix time.
    created_after: str | None = Query(
        None,
        description="Only memories created at or after this time: an ISO 8601 date or "
        "datetime, naive = UTC.",
    ),
    created_before: str | None = Query(
        None,
        description="Only memories created before this time (exclusive): an ISO 8601 date "
        "or datetime, naive = UTC.",
    ),
    observed_after: str | None = Query(
        None,
        description="Only memories whose `observed_at` is at or after this bound: an ISO "
        "8601 date (the start of that day, UTC) or datetime. A memory without "
        "`observed_at` never matches.",
    ),
    observed_before: str | None = Query(
        None,
        description="Only memories whose `observed_at` is before this bound (exclusive); "
        "the forms of `observed_after`.",
    ),
    event_after: str | None = Query(
        None,
        description="Only memories whose event (`event_start` to `event_end`) ends on or "
        "after this day: an ISO 8601 date, or a datetime, read as its UTC day. With "
        "`event_before`: the events that overlap the window. A memory without event "
        "dates never matches.",
    ),
    event_before: str | None = Query(
        None,
        description="Only memories whose event starts before this day (exclusive); the forms "
        "of `event_after`, a datetime past midnight UTC including its own day.",
    ),
):
    """List memories for the authenticated user.

    Args:
        user: Authenticated user
        db: Database session
        scope: Filter by scope (working or persistent)
        type: Filter by memory type
        context_id: Optional context ID. When present, the caller must have
            workspace-read access (uniform 404 via ``PermissionService`` on
            denial / non-existence). For shared contexts every member sees
            every memory regardless of original creator; for private contexts
            only the creator sees their own. Mirrors the graph routes'
            ``owner_filter = user_id if context.is_private else None`` pattern
            in ``api/routes/graph.py``.
        q: Optional case-insensitive substring filter applied to
            ``Memory.summary`` via SQL ``ILIKE``. Surrounding whitespace is
            stripped, and whitespace-only / empty values are normalized to
            ``None`` (no filter). Independent of ``owner_filter`` — works
            for both private (creator-only) and shared (all-members)
            contexts.
        tag_groups: The ``tag_groups`` parameter as sent: at least one tag of
            every group, instead of ``tags`` / ``tags_match``. A direct call
            that omits it passes the ``Depends`` default object, no filter.
        order_by: ``created_at``, ``trigger_from`` or (#3380) ``event_start``,
            the MCP list's order by event day.
        direction: #3380: ``asc`` or ``desc``; left out, the key's own
            default (:func:`_list_order`).
        limit: Maximum number of memories to return
        offset: Pagination offset
        never_delivered: #3022 review filter (``services.never_delivered``);
            needs ``context_id``. Tested with ``is True``: a direct call that
            omits it passes the truthy ``Query`` default object.
        include_turns: #3091: stored conversation turns are left out unless
            this is true or ``type`` is ``conversation``.
        source_ref: #3346: the creation source. Only a string is a filter: a
            direct call that omits it passes the ``Query`` default object.
        created_after, created_before, observed_after, observed_before,
            event_after, event_before: #3376: date bounds by the MCP list's
            rule, lower inclusive and upper exclusive
            (:func:`_list_date_filters`). Only a string is a bound.

    Returns:
        Paginated list of memories
    """
    try:
        # Extract user_id (supports both new and legacy session formats)
        # New format: {"user_id": "...", "sub": "...", ...}
        # Legacy format: {"sub": "...", ...} (backward compatibility)
        if isinstance(user, dict):
            user_id = user.get("user_id") or user.get("sub")
        else:
            user_id = getattr(user, "user_id", None) or getattr(user, "sub", None)

        if not user_id:
            raise ValueError("user_id or sub not found in user object")
        read_in = read_workspace(user) if isinstance(user, dict) else None
        if isinstance(user, dict):
            # An additional profile lists its one context, also when none is named.
            context_id = await read_context(db, user, context_id, operation="list")

        # #3022: without a context the scope is the caller's own id only (no
        # linked accounts), so "own" would mean less than with one.
        if never_delivered is True and context_id is None:
            raise ValidationError("never_delivered needs context_id", field="never_delivered")

        # `owner_filter` is `user_id` for private contexts (creator-only) or
        # the unscoped "my memories" view (no context_id), and `None` for
        # shared contexts (all workspace members see every memory).
        owner_filter: str | None = user_id
        context: Any = None
        if context_id is not None:
            # Raises 404 on non-existent context, non-member, or private-context
            # non-creator (CWE-639 uniform disclosure). Matches the graph routes.
            context = await PermissionService(db).resolve_context_for_workspace_read(
                user_id=user_id,
                context_id=context_id,
                key_workspace_id=read_in,
                # list: the cleanup surface stays usable under the lock
                capacity=CapacityPolicy.ALLOWED,
                # #3165: a refused list writes its access-event deny row.
                operation="list",
            )
            owner_filter = user_id if context.is_private else None

        # #3376: after the access check (an unreadable context is 404 whatever
        # the bounds say) and before any further statement.
        date_filters = _list_date_filters(
            created_after,
            created_before,
            observed_after,
            observed_before,
            event_after,
            event_before,
        )
        groups = _list_tag_groups(tag_groups)

        q_normalized, q_pattern = _list_q_pattern(q)
        tags_normalized = _list_tags(tags)

        # #1301: agent-binding read filter, SQL form (P0-2 context default-deny
        # + per-memory type/source subtraction). None for non-agent credentials
        # and shadow-mode scopes.
        binding_predicate = await binding_memory_sql_predicate(db)

        # ONE predicate list, applied to BOTH the page query and the count.
        # #1456: these used to be two hand-maintained sequences of ``if x:
        # query = query.where(...)`` / ``if x: count_query = ...``. They agreed,
        # but only by hand — and ``total`` must never act as an existence oracle
        # over rows the page filter excludes, nor pagination go inexact. Sharing
        # the list makes that structural instead of a review obligation (the
        # tag / window / geo blocks were already shared for exactly this reason;
        # this finishes the job).
        #
        # Soft-deleted rows are excluded: POST /forget sets ``deleted_at``
        # rather than removing the row, and the list must not surface tombstones.
        filters: list[Any]
        # #3091: tested with ``is True`` like never_delivered.
        with_turns = include_turns is True or type == MEMORY_TYPE_CONVERSATION
        if context_id is not None:
            # #3022: the scope of a one-context list, shared with the MCP list
            # and the never-delivered count. #1784: inside a private context
            # the caller may read, the caller's own includes what a linked
            # account wrote there.
            filters = listing_scope(
                context_id=context_id,
                owner_user_id=owner_filter,
                binding=binding_predicate,
                include_turns=with_turns,
            )
        else:
            filters = [Memory.deleted_at.is_(None)]
            if not with_turns:
                filters.append(not_turn_row_predicate())
            if binding_predicate is not None:
                filters.append(binding_predicate)
            if owner_filter is not None:
                # No context: the caller's own id only. A link never reaches
                # into a workspace the caller is not a member of, and nothing
                # scopes this view to one.
                filters.append(Memory.user_id == owner_filter)
                # #2325: ... in the contexts the caller reaches — the member
                # context access list (Migration 042) decides here as on every
                # context-addressed path, so a row in a workspace the caller
                # left or a context outside its list stays out of the view.
                filters.append(
                    await reachable_memory_filter(db, owner_filter, key_workspace_id=read_in)
                )
        if scope:
            filters.append(Memory.scope == scope)
        if type:
            filters.append(Memory.type == type)
        if q_pattern is not None:
            filters.append(Memory.summary.ilike(q_pattern, escape="\\"))
        tag_filter = _list_tag_filter(tags_normalized, tags_match)
        if tag_filter is not None:
            filters.append(tag_filter)
        filters.extend(tag_groups_predicates(groups))
        filters.extend(_list_window_filters(trigger_from, trigger_until))
        filters.extend(_list_geo_filters(lat_min, lat_max, lon_min, lon_max))
        filters.extend(date_filters)
        if never_delivered is True:
            # #3022: the one predicate the MCP list and the count use too.
            filters.extend(never_delivered_predicates(user_id))
        if isinstance(source_ref, str):
            # #3346: the predicate the MCP list uses too.
            filters.append(source_ref_predicate(source_ref))

        count_result = await db.execute(select(func.count(Memory.id)).where(*filters))
        total = count_result.scalar() or 0

        # order_by=trigger_from (#877) sorts ascending for upcoming-first Time
        # Memory listing; default stays created_at desc. #3376: the id breaks
        # ties in the key's direction, as the MCP list does, so an offset page
        # neither repeats nor skips a row of equal time. #3380: event_start,
        # and a direction for every key.
        order_clause = _list_order(order_by, direction)
        result = await db.execute(
            select(Memory).where(*filters).order_by(*order_clause).limit(limit).offset(offset)
        )
        memories = list(result.scalars().all())
        # #3376: one statement for the page, fail-soft; the rows are the ones
        # this reply shows the caller, which is the helper's contract.
        counts = await count_measurements_by_memory(db, [m.id for m in memories])
        memory_items = [_list_memory_item(m, counts.get(m.id, 0)) for m in memories]

        has_more = offset + len(memories) < total

        # Log presence + length of `q` rather than the value — user search
        # strings can carry PII or secrets the operator did not intend to
        # persist in log aggregation.
        logger.info(
            "memory_list_retrieved",
            user_id=user_id,
            count=len(memories),
            total=total,
            q_present=q_normalized is not None,
            q_len=len(q_normalized) if q_normalized else 0,
            tag_filter_count=len(tags_normalized or ()) + sum(map(len, groups)),
            never_delivered=never_delivered is True,
        )

        # #3165 (§4.3): the list's access-event row (people at ``all``, agents
        # with the read-lane setting). ``q`` is recorded as given, never its
        # text. Without a context the view spans every context the caller
        # reaches: one row per context of the page (_emit_list_all_rows).
        from services.memory_access_event_writer import emit_read_success

        list_extra = {"has_q": True} if q_normalized is not None else None
        if context is not None:
            await emit_read_success(
                "list",
                workspace_id=context.workspace_id,
                user_id=user_id,
                context_id=context.id,
                context_private=bool(context.is_private),
                result_count=len(memories),
                lane="memory_list",
                extra=list_extra,
            )
        else:
            await _emit_list_all_rows(memories, user_id=user_id, extra=list_extra)

        return MemoryListResponse(memories=memory_items, total=total, has_more=has_more)

    except (HTTPException, MemoryCloudException):
        raise
    except Exception as e:
        logger.error("list_memories_failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list memories",
        ) from e


@router.get("/access-patterns")
async def get_access_patterns(
    user: APIKeyOrSessionUser,
    context_id: UUID | None = Query(
        None, description="Optional context ID (defaults to current context)"
    ),
    db: AsyncSession = Depends(get_db),
    days: int = 30,
) -> dict[str, Any]:
    """Get memory access patterns and analytics for specified or current context.

    Issue #82: Now context-scoped - returns patterns for specified or current context.

    Returns most accessed memories, type distribution, and access timeline.

    Args:
        user: Authenticated user
        context_id: Optional context ID (defaults to current context)
        db: Database session
        days: Number of days to analyze (default: 30)

    Returns:
        Access pattern statistics for specified or current context
    """
    try:
        user_id = user["user_id"]
        # Issue #246: current_context_id removed - use provided context_id or None
        target_context_id = context_id if context_id else None

        from datetime import timedelta

        from sqlalchemy import and_, desc, func

        # Single Collection Migration: Get workspace_id and context_id for filtering
        target_workspace_id = None
        # The caller's own memories; inside a private context that includes
        # what a linked account wrote there (#1784, #1807), as /memory/list and
        # /memory/stats do for a private context. In a shared context this view
        # stays the caller's own (list and stats there count every author).
        owner_predicate: Any = Memory.user_id == user_id
        if target_context_id:
            # SECURITY (#1011 / #383 / #963): resolve via the shared
            # workspace-read chokepoint for uniform-404 disclosure AND API-key
            # workspace confinement — parity with /memory/stats and /memory/list.
            context = await PermissionService(db).resolve_context_for_workspace_read(
                user_id=user_id,
                context_id=target_context_id,
                key_workspace_id=user.get("api_key_workspace_id"),
                capacity=CapacityPolicy.ALLOWED,  # access patterns: usage metadata, not content
            )
            target_workspace_id = context.workspace_id
            if context.is_private:
                owner_predicate = owned_by(Memory.user_id, user_id)

        cutoff = utcnow() - timedelta(days=days)

        # Build base filter
        base_filter = [
            owner_predicate,
            Memory.deleted_at.is_(None),
        ]
        if target_workspace_id:
            base_filter.append(Memory.workspace_id == target_workspace_id)
        if target_context_id:
            base_filter.append(Memory.context_id == target_context_id)
        else:
            # #2325: with no context, the caller's own memories in the
            # contexts it reaches (the member context access list), as
            # /memory/list and /memory/stats.
            base_filter.append(
                await reachable_memory_filter(
                    db, user_id, key_workspace_id=user.get("api_key_workspace_id")
                )
            )

        # #1301: agent-binding read filter (context default-deny + type/source
        # subtraction) on the most-accessed page AND every aggregate — a
        # grouped count over denied rows is an existence oracle. None for
        # non-agent credentials and shadow-mode scopes.
        binding_predicate = await binding_memory_sql_predicate(db)
        if binding_predicate is not None:
            base_filter.append(binding_predicate)

        # Most accessed memories (TOP 10)
        most_accessed_result = await db.execute(
            select(Memory)
            .where(and_(*base_filter, Memory.last_used_at.isnot(None)))
            .order_by(desc(Memory.access_count))
            .limit(10)
        )
        most_accessed = list(most_accessed_result.scalars().all())

        # Type distribution
        type_dist_result = await db.execute(
            select(Memory.type, func.count(Memory.id))
            .where(and_(*base_filter))
            .group_by(Memory.type)
        )
        type_distribution = {row[0]: row[1] for row in type_dist_result.all()}

        # Recent access count
        recent_access_result = await db.execute(
            select(func.count(Memory.id)).where(and_(*base_filter, Memory.last_used_at >= cutoff))
        )
        recent_access_count = recent_access_result.scalar() or 0

        return {
            "most_accessed": [
                {
                    "memory_id": str(m.id),
                    "summary": m.summary,
                    "type": m.type,
                    "access_count": m.access_count,
                    "last_used_at": to_utc_iso(m.last_used_at),
                }
                for m in most_accessed
            ],
            "type_distribution": type_distribution,
            "recent_access_count": recent_access_count,
            "analysis_days": days,
        }

    except (MemoryCloudException, HTTPException):
        # Uniform-404 authz denials (#1011) and explicit HTTP errors must
        # surface as-is, not be masked as a generic 500.
        raise
    except Exception as e:
        logger.error("access_patterns_failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve access patterns",
        ) from e
