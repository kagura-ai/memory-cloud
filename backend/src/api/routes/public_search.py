"""Public Search API routes.

Issue #238: Public REST API for external access to public contexts.

Provides search endpoints for public contexts with schema-aware responses.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
    model_validator,
)
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.api_keys import (
    APIKeyManager,
    VerifiedKey,
    bound_key_owner_holds_context_workspace,
)
from auth.dependencies import get_api_key
from config.plan_tiers import get_plan_tier
from db.base import get_db
from db.redis import WindowSlot, incrby_counter, return_window_slot, take_window_slot
from db.vector_store import get_active_store
from mcp_server.public.publication import ServingEndpoint
from mcp_server.public.scope import (
    PUBLISHED_DOCUMENT_COLUMNS,
    documents_by_point,
    is_document_point,
    public_rows,
    published_rows,
    rows_named_by_points,
)
from models.auth import Context, Workspace
from models.memory import Memory
from models.public_mcp import PublicMcpEndpoint
from models.resource import ResourceSchema
from models.schemas import RecallHybridWeights
from services.capacity_lock import ensure_not_capacity_locked
from services.plan_suspension import ensure_public_serving_allowed
from services.public_search_filters import SearchFilterRefusedError, resolve_public_filters
from services.public_search_usage import (
    NULL_RECORD,
    SearchRecord,
    VisitorHeaderSource,
    public_search_recording_enabled,
    start_bound_record,
    visitor_header_source,
)
from services.public_usage_budget import (
    PublicUsageBudgetUnavailable,
    charge_public_usage,
    public_usage_budget_limit,
)
from services.recall_timings import RecallTimings
from services.resource_indexer import (
    project_resource_payload,
    public_field_names,
    resource_document_text,
)
from services.resource_lookup import get_latest_schema
from services.search_service import SearchService
from services.workspace_slot_gate import ensure_slot_active
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import (
    APIKeyError,
    AuthorizationError,
    EmbeddingSpendCapExceeded,
    NotFoundException,
    PublicUsageBudgetExhaustedError,
    PublicUsageBudgetUnavailableError,
    RateLimitError,
    TemporarilyUnavailableError,
)
from utils.hybrid_weights import validate_hybrid_weights
from utils.logger import get_logger
from utils.query_log import query_log_fields
from utils.resource_field_filter import (
    MAX_FILTER_FIELDS,
    MAX_FILTER_VALUE_LENGTH,
    MAX_FILTER_VALUES,
    RESOURCE_FIELDS_FILTER_KEY,
    RESOURCE_SCOPE_FILTER_KEY,
)
from utils.usage_logger import log_usage

logger = get_logger(__name__)

router = APIRouter(prefix="/public", tags=["public-search"])


# ============================================================================
# Pydantic Models
# ============================================================================


# #3261: one value of a field filter (exact, case-sensitive), and a field's
# value: one string or a list of them (OR). Strict: a number or a boolean is
# refused, not turned into a string.
FilterValue = Annotated[
    str, StringConstraints(strict=True, min_length=1, max_length=MAX_FILTER_VALUE_LENGTH)
]
FilterValues = (
    FilterValue | Annotated[list[FilterValue], Field(min_length=1, max_length=MAX_FILTER_VALUES)]
)
FilterField = Annotated[str, StringConstraints(min_length=1, max_length=100)]


class PublicSearchRequest(BaseModel):
    """Public search request."""

    query: str = Field(..., min_length=1, max_length=500, description="Search query")
    limit: int = Field(10, ge=1, le=100, description="Maximum results (default: 10, max: 100)")
    # #3035: the public search never reranks, whoever calls it. The field stays
    # so that clients which still send it keep working.
    use_rerank: bool = Field(
        False, deprecated=True, description="Ignored: the public search never reranks."
    )
    search_mode: str = Field(
        "hybrid",
        pattern="^(hybrid|semantic|keyword)$",
        description="Search mode: hybrid (default), semantic, keyword",
    )
    # #3149: this search's own hybrid weights; see RecallRequest.semantic_weight.
    semantic_weight: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        strict=True,
        allow_inf_nan=False,
        description=(
            "Semantic weight for this search only (0-1, with bm25_weight, the two "
            "summing to 1). Ranks this response with weighted fusion in place of the "
            "context's weights and fusion; hybrid search_mode only."
        ),
    )
    bm25_weight: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        strict=True,
        allow_inf_nan=False,
        description="Keyword (BM25) weight for this search only; see semantic_weight.",
    )
    # #3261: resource rows by fields the context's schema makes filterable.
    filters: (
        Annotated[dict[FilterField, FilterValues], Field(max_length=MAX_FILTER_FIELDS)] | None
    ) = Field(
        default=None,
        description=(
            "Only rows whose field has one of the given values: "
            '{"<field>": "<value>" | ["<value>", ...]}. Values of one field '
            "are OR, fields are AND; matching is exact and case-sensitive. "
            f"At most {MAX_FILTER_FIELDS} fields, {MAX_FILTER_VALUES} values per "
            f"field, {MAX_FILTER_VALUE_LENGTH} characters per value. A field "
            "qualifies when the context's resource schema declares it public, "
            "of type text and hinted facet (or it is record_type of a "
            "registered feed schema); any other field is refused with 422 "
            "VAL-001 (details.reason filter_field_not_filterable). Null or "
            "{} means no filter."
        ),
    )

    @model_validator(mode="after")
    def _check_hybrid_weights(self) -> PublicSearchRequest:
        """#3149: both or neither, summing to 1, hybrid search_mode only."""
        validate_hybrid_weights(self.semantic_weight, self.bm25_weight, self.search_mode)
        return self


class PublicSearchResultMetadata(BaseModel):
    """The public fields of one published document.

    ``facets``, ``sortable`` and ``metadata`` hold only the fields the
    resource's latest schema classifies as public (``metadata``: all of them;
    ``facets`` / ``sortable``: those its index hints name). Nothing else of the
    stored row or its search index entry is returned.
    """

    model_config = ConfigDict(extra="forbid")

    doc_id: str | None = Field(None, description="The document's id in the resource.")
    resource_id: str | None = Field(None, description="The published resource's slug.")
    version: int | None = Field(None, description="The document version.")
    updated_at: str | None = Field(None, description="When the document version was ingested.")
    type: str | None = Field(None, description="The entry's type.")
    tags: list[str] = Field(default_factory=list, description="The entry's tags.")
    facets: dict[str, Any] = Field(default_factory=dict, description="Public categorical fields.")
    sortable: dict[str, Any] = Field(
        default_factory=dict, description="Public numeric / date fields."
    )
    metadata: dict[str, Any] = Field(default_factory=dict, description="All public fields.")


class PublicSearchResult(BaseModel):
    """Single search result with schema-aware formatting."""

    memory_id: str
    content: str
    score: float
    metadata: PublicSearchResultMetadata
    highlighted: dict | None = None


class PublicSearchResponse(BaseModel):
    """Public search response."""

    status: str = "success"
    query: str
    results: list[PublicSearchResult]
    count: int
    context_id: str
    resource_id: str | None = None
    schema_version: int | None = None
    # #1515: set only when the semantic arm was unavailable and this search was
    # served from BM25 alone. It matters more here than on /recall: `score`
    # silently changes basis (normalized 0-1 hybrid score vs raw unbounded
    # BM25), and an integration thresholding on it would otherwise ingest a
    # different distribution as if it were healthy — with a 200, so nothing
    # signals a retry either.
    degraded: bool | None = None
    degraded_reason: str | None = None
    # #3149: present only when the request carried semantic_weight / bm25_weight.
    hybrid_weights: RecallHybridWeights | None = Field(
        default=None,
        description=(
            "The request's semantic_weight / bm25_weight and the fusion used with "
            "them (always weighted). Present only when the request carried weights."
        ),
    )

    # No return annotation on purpose (as RecallResponse._omit_unset_order).
    @model_serializer(mode="wrap")
    def _omit_unset_hybrid_weights(self, handler: SerializerFunctionWrapHandler):
        """#3149: a search without weights answers exactly as before."""
        payload = handler(self)
        if isinstance(payload, dict) and self.hybrid_weights is None:
            payload.pop("hybrid_weights", None)
        return payload


# ============================================================================
# Rate Limiting
# ============================================================================


async def check_public_search_rate_limit(
    context_id: UUID,
    limit_per_minute: int = 50,
) -> bool:
    """Count an anonymous search in the context's shared per-minute bucket.

    Every search without a public-bound key is anonymous here, whether or
    not the request carries a session cookie (#2823).

    Args:
        context_id: Context ID
        limit_per_minute: Rate limit (default: 50/min per context)

    Returns:
        ``True`` when the bucket counted the request; ``False`` when Redis
        could not be read (the bucket fails open, and the caller decides:
        a search charged to the public usage budget is refused then, #2805).

    Raises:
        RateLimitError: If rate limit exceeded
    """
    # ``incrby_counter``
    # post-checks the TTL via ``TTL`` and sets ``EXPIRE`` whenever absent —
    # avoiding the race in the older ``increment_counter`` where two
    # concurrent first-increments could leave the key with no TTL (counter
    # grows forever, locking the bucket into permanent 429). Same primitive
    # the new #626 bound-key bucket uses.
    redis_key = f"public_search:{context_id}:minute"

    try:
        current_count = await incrby_counter(redis_key, amount=1, ttl=60)

        if current_count > limit_per_minute:
            logger.warning(
                "public_search_rate_limit_exceeded",
                context_id=context_id,
                current=current_count,
                limit=limit_per_minute,
            )
            raise RateLimitError(
                message=f"Public search rate limit exceeded: {current_count}/{limit_per_minute} per minute",
                retry_after=60,
                reason="anonymous_limit",
            )

        logger.debug(
            "public_search_rate_limit_checked",
            context_id=context_id,
            current=current_count,
            limit=limit_per_minute,
        )
        return True

    except RateLimitError:
        raise
    except Exception as e:
        # Redis errors should not block search (fail open) — except on the
        # path charged to the public usage budget, where the caller refuses.
        logger.error("redis_rate_limit_check_failed", error=str(e))
        return False


async def _has_live_publication(db: AsyncSession, context_id: UUID) -> bool:
    """Whether the context has a live (not revoked) public MCP endpoint (#2805).

    One ``EXISTS`` on the partial unique index of live publications.
    """
    return bool(
        await db.scalar(
            select(
                exists().where(
                    PublicMcpEndpoint.context_id == context_id,
                    PublicMcpEndpoint.revoked_at.is_(None),
                )
            )
        )
    )


async def _charge_public_usage_budget(
    db: AsyncSession, context: Context, *, bucket_counted: bool
) -> None:
    """Charge an anonymous search to the workspace's public usage budget (#2805).

    Only when the operator switch is on and the context has a live public MCP
    publication (the rows the MCP endpoint serves); otherwise nothing is
    counted, as before. On the charged path a unit is charged only to a
    request the per-minute bucket admitted: an unreadable bucket refuses.

    Raises:
        PublicUsageBudgetUnavailableError: The bucket was not read, or the
            charge failed (fail closed, 503).
        PublicUsageBudgetExhaustedError: The period's calls are used (429).
    """
    limit = public_usage_budget_limit()
    if limit is None:
        return
    if not await _has_live_publication(db, context.id):
        return
    if not bucket_counted:
        raise PublicUsageBudgetUnavailableError()
    # The charge checks out a connection of its own. Release the request's
    # first (it has only read so far; ``expire_on_commit=False`` keeps the
    # loaded context and workspace usable), so a request never holds one
    # connection while it waits for a second: enough concurrent anonymous
    # searches would otherwise drain the pool and all fail closed together
    # (hold-and-wait), stalling every other request meanwhile. The search
    # checks a connection out again afterwards.
    await db.commit()
    try:
        charge = await charge_public_usage(context.workspace_id, limit=limit, db=db)
    except PublicUsageBudgetUnavailable as exc:
        raise PublicUsageBudgetUnavailableError() from exc
    if not charge.admitted:
        raise PublicUsageBudgetExhaustedError(
            retry_after=charge.retry_after_seconds or 60,
        )


async def check_bound_key_rate_limit(key_id: int, limit_per_minute: int) -> bool:
    """Per-key rate-limit bucket for public-bound API key access (#626).

    Uses a dedicated Redis bucket keyed on the API key id, so attributed
    consumers do not share the anonymous ``public_search:{ctx}:minute``
    bucket — and one bound key being scraped does not exhaust the quota
    for anonymous users or for the owner's other bound keys.

    Args:
        key_id: ``api_keys.id`` of the public-bound key.
        limit_per_minute: Per-key per-minute quota from the workspace plan
            (``PlanTier.bound_public_calls_per_minute``). When 0, every
            request is treated as quota-exceeded so the route returns 429
            instead of silently allowing unlimited traffic — keys should
            not have been mintable on such a plan in the first place
            (tier gate at create time), but defensive enforcement here
            keeps the contract honest.

    Returns:
        ``True`` when the bucket counted and admitted the request; ``False``
        when Redis could not be read (the bucket fails open, mirroring the
        anonymous bucket, and nothing counted the request: #3054 then keeps
        its pre-key slot).

    Raises:
        RateLimitError: If the per-minute bucket is exhausted.
    """
    if limit_per_minute <= 0:
        raise RateLimitError(
            message="Public-bound API key quota not provisioned for this plan",
            retry_after=60,
            reason="key_not_provisioned",
        )

    redis_key = f"public_bound_key:{key_id}:minute"
    # Use ``incrby_counter`` rather than ``increment_counter`` here: the
    # older variant only sets TTL when ``count == 1``, so two concurrent
    # first-increments leave the key with no expiration (counter grows
    # forever). ``incrby_counter`` post-checks the TTL via ``TTL`` and
    # sets it whenever absent — race-window stays advisory-bounded.
    try:
        current_count = await incrby_counter(redis_key, amount=1, ttl=60)
        if current_count > limit_per_minute:
            logger.warning(
                "public_bound_key_rate_limit_exceeded",
                key_id=key_id,
                current=current_count,
                limit=limit_per_minute,
            )
            raise RateLimitError(
                message=(
                    f"Public-bound API key rate limit exceeded: "
                    f"{current_count}/{limit_per_minute} per minute"
                ),
                retry_after=60,
                reason="key_limit",
            )
        logger.debug(
            "public_bound_key_rate_limit_checked",
            key_id=key_id,
            current=current_count,
            limit=limit_per_minute,
        )
        return True
    except RateLimitError:
        raise
    except Exception as e:
        logger.error("redis_bound_key_rate_limit_check_failed", error=str(e))
        return False


async def check_pre_auth_rate_limit(
    context_id: UUID, limit_per_minute: int = 200
) -> WindowSlot | None:
    """Pre-auth rate-limit bucket — protects against invalid-key DB DoS.

    Without this gate, any caller can hammer the public endpoint with
    ``Authorization: Bearer <random>`` headers: each request reaches
    ``APIKeyManager.verify_key`` (a SELECT on the unique ``key_hash``
    index) BEFORE the anonymous shared 50/min bucket is consulted —
    turning the route into an unauthenticated DB-backed key-verification
    oracle and amplifying the DB load per attacker-request.

    Strategy: a cheap Redis check keyed on ``context_id`` runs BEFORE
    ``verify_key``. The default 200/min/context is 4× the anonymous 50/
    min cap, so legitimate bound-key callers (whose per-key quotas are
    typically 100/min on PRO) are not the binding constraint — the
    per-key bucket trips first. Invalid-key spammers, however, get
    throttled at 200/min total per context regardless of how many
    distinct keys they cycle through.

    #3054: a request whose public-bound key verified and whose own per-key
    bucket admitted it gives its slot back (``refund_pre_auth_slot``), so a
    valid key does not spend this limit; every other request with a key keeps
    it. The slot is counted with ``take_window_slot`` (one transaction, the
    first request of a window gives the counter its expiry), which remembers
    the window it was counted in, so a slot is only ever given back to that
    window.

    Args:
        context_id: Target context UUID — bucket scope.
        limit_per_minute: Pre-auth requests/minute cap (default 200).

    Returns:
        The request's slot; None when Redis could not be read (fail-open:
        nothing was counted, so there is nothing to give back).

    Raises:
        RateLimitError: If the per-minute bucket is exhausted (the request
            keeps its slot).
    """
    redis_key = f"public_search_pre_auth:{context_id}:minute"
    try:
        slot = await take_window_slot(redis_key, ttl=60)
        current_count = slot.count
        if current_count > limit_per_minute:
            logger.warning(
                "public_search_pre_auth_rate_limit_exceeded",
                context_id=context_id,
                current=current_count,
                limit=limit_per_minute,
            )
            raise RateLimitError(
                message=(
                    f"Pre-auth rate limit exceeded: {current_count}/{limit_per_minute} per minute"
                ),
                retry_after=60,
                reason="pre_auth_limit",
            )
        return slot
    except RateLimitError:
        raise
    except Exception as e:
        logger.error("redis_pre_auth_rate_limit_check_failed", error=str(e))
        return None


async def refund_pre_auth_slot(slot: WindowSlot) -> None:
    """Give a request's pre-key slot back (#3054).

    Called once, only after the request's public-bound key verified and its
    own per-key bucket counted and admitted it. ``return_window_slot`` gives
    the slot back only to the window it was counted in, while that window
    holds it: never below zero, never into a later window. A return that
    fails leaves the slot spent (logged), the direction that never weakens
    the limit.
    """
    try:
        returned = await return_window_slot(slot)
    except Exception as e:
        logger.error("redis_pre_auth_refund_failed", error_type=type(e).__name__)
        return
    logger.debug("public_search_pre_auth_slot_returned", returned=returned)


async def _resolve_public_attribution(
    api_key: str | None,
    context_id: UUID,
    db: AsyncSession,
) -> VerifiedKey | None:
    """Resolve an optional Bearer API key for public endpoint attribution.

    Issue #626. Returns ``None`` for anonymous (no Authorization header) so
    the caller falls through to the existing rate-limit bucket. Returns a
    ``VerifiedKey`` for a valid public-bound key whose binding matches the
    URL ``context_id``. Raises ``HTTPException`` directly for any failure
    so the IDOR / authn / authz contract is enforced BEFORE the route
    reads any context data.

    Status codes (matches the route docstring's ``Errors:`` section):

    - ``401`` for authentication failure (invalid / expired / revoked key,
      or a public-bound key whose owner does not belong to the live
      workspace of its context: the same answer).
    - ``403`` for authorization failure (key authenticates but is owner /
      workspace-scoped, or is bound to a different context).
    """
    if api_key is None:
        return None

    verified = await APIKeyManager(db).verify_key(api_key)
    if verified is None:
        # Authentication failure — invalid hash, revoked, or expired.
        raise APIKeyError("Invalid or expired API key")

    # A public-bound key serves only while its owner belongs to the live
    # workspace of its context, as a workspace-scoped key does (#2928). Checked
    # before anything else reads the key, with an unknown key's answer; the
    # request's rollback drops the ``last_used_at`` that ``verify_key`` wrote.
    if verified.bound_context_id is not None and not (
        await bound_key_owner_holds_context_workspace(
            db, user_id=verified.user_id, context_id=verified.bound_context_id
        )
    ):
        logger.warning(
            "public_bound_key_rejected_owner_not_in_workspace",
            key_prefix=verified.key_prefix,
            requested_context_id=str(context_id),
        )
        raise APIKeyError("Invalid or expired API key")

    if verified.bound_context_id is None:
        # Valid key (owner / workspace-scoped) without a public binding.
        raise AuthorizationError(
            message=(
                "API key is not bound to a public context; "
                "use a public-bound key or omit Authorization for anonymous access"
            )
        )

    if verified.bound_context_id != context_id:
        # CWE-639 (IDOR) — key is bound to a different context than the URL
        # asks for. 403 rather than 404 so we don't leak URL-context existence.
        logger.warning(
            "public_bound_key_scope_violation",
            requested_context_id=str(context_id),
            bound_context_id=str(verified.bound_context_id),
        )
        # Intentional override of AuthorizationError's default uniform message:
        # the BOUND_SCOPE_VIOLATION marker is a documented client signal and
        # leaks no resource existence (the bound_context_id stays log-only, and
        # the handler strips details). Do NOT "normalize" this back to the
        # default message — a test asserts this marker is visible.
        raise AuthorizationError(
            message="API key is bound to a different context (BOUND_SCOPE_VIOLATION)"
        )

    return verified


# ============================================================================
# Results: each row once, only the published resource's documents (#3035)
# ============================================================================


@dataclass(frozen=True)
class _Hit:
    """One search hit: the point it matched, its score and the point's stored payload.

    ``point_id`` is the vector store point id (``None`` when it is not a
    UUID): it decides which row the hit names (``scope.documents_by_point``),
    never the payload's ``memory_id``.
    """

    point_id: UUID | None
    score: float
    payload: dict[str, Any]


def _point_uuid(point_id: Any) -> UUID | None:
    try:
        return UUID(str(point_id))
    except ValueError:
        return None


def _public_result(
    row: Any, score: float, document: dict[str, Any] | None, schema: ResourceSchema | None
) -> PublicSearchResult:
    """The public view of one published document.

    ``document`` is the payload of the row's current point (its
    ``summary_embedding_id``) when that point was hit, else ``None``. The
    document's fields are the ones that point stored (public when it was
    indexed), projected again with the resource's latest schema, so a field a
    newer schema made non-public is neither returned nor in ``content``.
    ``content`` is the projected text the indexer builds
    (``resource_document_text``) from those fields; without the current
    point's fields the result answers with the row's summary. Identity,
    version, type and tags come from the row.
    """
    payload = document or {}
    stored = payload.get("metadata")
    doc_id = row.resource_doc_id
    if isinstance(stored, dict):
        definitions = list(schema.field_definitions or []) if schema is not None else []
        projected = project_resource_payload(stored, definitions)
        content = resource_document_text(projected, doc_id or "")
    else:
        projected = {"facets": {}, "sortable": {}, "metadata": {}}
        content = row.summary or ""
    updated_at = payload.get("updated_at")
    return PublicSearchResult(
        memory_id=str(row.id),
        content=content,
        score=score,
        metadata=PublicSearchResultMetadata(
            doc_id=doc_id,
            resource_id=row.resource_id,
            version=row.resource_version,
            updated_at=updated_at if isinstance(updated_at, str) else to_utc_iso(row.updated_at),
            type=row.type,
            tags=list(row.tags or []),
            facets=projected["facets"],
            sortable=projected["sortable"],
            metadata=projected["metadata"],
        ),
        highlighted=None,
    )


async def _filter_results(
    db: AsyncSession,
    *,
    context: Context,
    hits: list[_Hit],
    limit: int,
    schema: ResourceSchema | None,
    publication: ServingEndpoint | None = None,
) -> tuple[list[PublicSearchResult], tuple[str, ...] | None, int]:
    """Answer each row once, and only the published resource's live documents (#3035).

    Reads the rows the hits' point ids name once (``scope.rows_named_by_points``:
    the row's id or its current point, ``summary_embedding_id``), in a
    savepoint on the request session, keeping the published resource's
    documents only, by the rule public MCP serves by (``scope.published_rows``
    in the read: rows of the context's workspace and context that the
    resource indexer wrote for the resource the context publishes, not
    deleted; then ``scope.documents_by_point``, which applies
    ``scope.is_published_document`` and resolves each hit to its row exactly
    as public MCP ``recall`` does). A hit on any other point names no row,
    whatever ``memory_id`` its payload carries: the previous version's point
    the indexer keeps after re-pointing a row, or a superseded point not yet
    removed, would otherwise answer the row with old values.

    Each row is answered once, at the position and score of its first
    (best-ranked) hit, with the fields its current point stored when that
    point is among the hits, wherever it ranked (a row hit through a point
    under its own id ranks there but serves no stored fields from it), in
    search order, cut to ``limit``, each projected to its public fields
    (``_public_result``). A hit id that is not a UUID names no row and is
    dropped. A context without a resource keeps nothing. When the read fails
    nothing is kept (one warning with the error class only): without it no
    row is known to be a published document.

    With ``publication`` (a recorded search) the same read also tells, per
    row, whether the public MCP endpoint serves it (``public_rows``, the MCP
    predicate), for the event's documents.

    Returns:
        The kept results; one document id per kept result, in response order
        (the row's ``resource_doc_id`` when the publication serves it, else
        ``""``, so later ranks stay true), or ``None`` without a publication
        or when the read failed; and how many hits de-duplication and the
        read removed (the cut to ``limit`` is not counted).
    """
    point_ids = {hit.point_id for hit in hits if hit.point_id is not None}
    if not point_ids or context.resource_id is None:
        kept: list[PublicSearchResult] = []
        return kept, (() if publication is not None else None), len(hits)
    columns: list[Any] = [
        Memory.id,
        *PUBLISHED_DOCUMENT_COLUMNS,
        Memory.summary,
        Memory.type,
        Memory.tags,
        Memory.updated_at,
    ]
    if publication is not None:
        columns.append(public_rows(publication).label("in_publication"))
    statement = select(*columns).where(
        rows_named_by_points(point_ids),
        published_rows(context.workspace_id, context.id, context.resource_id),
    )
    try:
        async with db.begin_nested():
            rows = (await db.execute(statement)).all()
    except Exception as exc:
        logger.warning("public_search_filter_unread", error_type=type(exc).__name__)
        return [], None, len(hits)
    by_point = documents_by_point(rows)
    first: dict[Any, tuple[Any, float]] = {}
    documents: dict[Any, dict[str, Any]] = {}
    for hit in hits:
        row = by_point.get(hit.point_id) if hit.point_id is not None else None
        if row is None:
            continue
        first.setdefault(row.id, (row, hit.score))
        if row.id not in documents and is_document_point(row, hit.point_id):
            documents[row.id] = hit.payload
    ranked = list(first.values())
    kept_rows = ranked[:limit]
    kept = [_public_result(row, score, documents.get(row.id), schema) for row, score in kept_rows]
    doc_ids: tuple[str, ...] | None = None
    if publication is not None:
        served_ids: list[str] = []
        for row, _score in kept_rows:
            served = bool(row.in_publication) and row.resource_doc_id is not None
            served_ids.append(str(row.resource_doc_id) if served else "")
        doc_ids = tuple(served_ids)
    return kept, doc_ids, len(hits) - len(ranked)


async def _load_schema(db: AsyncSession, context: Context) -> ResourceSchema | None:
    """The latest schema of the context's resource, or ``None`` without one."""
    if context.resource_id is None:
        return None
    return await get_latest_schema(db, context.workspace_id, context.resource_id)


# ============================================================================
# Public Search Endpoint
# ============================================================================


@router.post("/{context_id}/search", response_model=PublicSearchResponse)
async def public_search(
    context_id: UUID,
    request: PublicSearchRequest,
    api_key: str | None = Depends(get_api_key),
    db: AsyncSession = Depends(get_db),
    visitor: VisitorHeaderSource = Depends(visitor_header_source),
):
    """Search public context with schema-aware response formatting.

    Issue #238: Public REST API for external systems (EC inventory, docs, etc.).
    Issue #626: Optional API-key attribution via ``Authorization: Bearer
    <kagura_…>``. A bound key gets a per-key rate-limit bucket and audit
    attribution; an unbound key (owner / workspace-scoped) is rejected so
    callers don't accidentally route their primary credentials through a
    public path. Anonymous access continues to work without any header.

    The route does not read the session (#2823): a request with a session
    cookie is served, counted and refused exactly like one without it.

    Authentication:
        - Public-bound API key (#626) — per-key rate limit, audit-attributed
        - Anonymous access, session cookie or not (rate limited to 50
          req/min per context, shared)

    No caller is reranked (#3035): ``use_rerank`` is accepted and ignored.

    Results list each row once and only the live documents of the resource the
    context publishes (#3035), so a search can return fewer than ``limit``
    results; a public context without a resource returns none. A result
    carries the document's public fields under the resource's latest schema
    (``PublicSearchResultMetadata``), never the stored row or index entry.

    A bound key's last-used time is committed once the key passes the context
    check (404 / 403 above), before the search runs, also when its own
    per-minute bucket or its plan then refuses the search.

    Owner statistics (#3035, while ``PUBLIC_SEARCH_TELEMETRY_ENABLED`` is on):
    a search made with a bound key of a context whose public MCP endpoint is
    serving is recorded as a usage event of that endpoint (route ``rest``,
    caller ``bound_key``). Such a key may send ``Kagura-Visitor: <value>``
    (1-64 characters of ``[A-Za-z0-9_-]``); the value is turned at once into a
    daily key and never stored as sent; a malformed or repeated header is
    ignored, never refused. Anonymous searches are never recorded and their
    ``Kagura-Visitor`` is never read.

    Rate Limits:
        - Anonymous access: 50 requests/minute per context (shared bucket)
        - Public-bound key: per-key bucket from workspace plan tier
          (``bound_public_calls_per_minute``)
        - Public usage budget (#2805, when MCP_PUBLIC_USAGE_BUDGET_ENABLED
          is on): an anonymous search of a context with a live public MCP
          publication is charged to the workspace's seven-day budget, shared
          with its public MCP endpoints (docs/public-usage-budget.md).
          Bound keys are never charged.

    Request:
        POST /api/v1/public/{context_id}/search
        Headers:
            Authorization: Bearer kagura_…    (optional; required only for
                                               attributed/bound-key access)
        Body:
        {
            "query": "商品名 価格",
            "limit": 10,
            "filters": {"record_type": ["product", "faq"]}   (optional, #3261)
        }

    Field filters (#3261): ``filters`` keeps resource rows whose field has one
    of the given values (exact, case-sensitive; values OR, fields AND) in every
    search mode. Only fields the context's latest resource schema declares
    public, of type ``text`` and hinted ``facet`` qualify, plus ``record_type``
    of a registered feed schema. A filtered search is one request against the
    same rate limit; absent, ``null`` or ``{}`` is an unfiltered search.

    Response:
        {
            "status": "success",
            "query": "商品名 価格",
            "results": [
                {
                    "memory_id": "...",
                    "content": "商品名: ..., 価格: ...",
                    "score": 0.95,
                    "metadata": {...},
                    "highlighted": {...}
                }
            ],
            "count": 5,
            "context_id": "...",
            "resource_id": "ec_products",
            "schema_version": 1
        }

    Errors:
        - 401: API key supplied but invalid / expired
        - 403: Context is not public, OR API key is not public-bound, OR
               API key is bound to a different context (CWE-639 IDOR)
        - 404: Context not found
        - 422: ``VAL-001`` — a malformed body (``details.errors``), or a
               ``filters`` field the context cannot filter on
               (``details.reason`` ``filter_field_not_filterable``, with
               ``details.field`` and ``details.filterable_fields``), or
               filters on a server whose vector store is not Qdrant
               (``filters_not_supported``) (#3261). Checked after the rate
               bucket and before the usage budget charge.
        - 429: ``RATE-001`` with ``details.reason`` (#3035):
               ``anonymous_limit`` (the context's shared bucket),
               ``pre_auth_limit`` (requests with ``Authorization`` per
               context), ``key_limit`` (the bound key's own bucket) or
               ``key_not_provisioned`` (the plan gives bound keys no
               allowance); or the workspace's plan has no public API
               allowance (#1939), or ``usage_budget_exhausted`` (#2805,
               ``Retry-After`` 60–3600 s)
        - 503: ``temporarily_unavailable`` — on the budget-charged path, the
               budget store failed or the per-minute bucket could not be
               read (#2805, ``Retry-After: 60``); or the workspace cannot
               run searches for now (#3035, ``Retry-After: 300``, no reason
               given)
    """
    start_time = utcnow()
    # #3035: the clock of a recorded search's duration (the whole route).
    started = time.perf_counter()
    # #3035: the stage clock behind both result lines (no query text).
    timings = RecallTimings()

    # 1a. Pre-auth rate limit when an Authorization header is supplied.
    # Without this, an attacker could bypass the anonymous 50/min bucket
    # by sending invalid-key Authorization headers — each request would
    # reach ``verify_key`` (a DB SELECT) before any rate-limit check,
    # turning the endpoint into a DB-DoS amplifier and a key-verification
    # oracle. The cheap Redis check here runs BEFORE ``verify_key`` so
    # invalid-key floods are bounded.
    # #3054: the slot this request took, given back once its bound key's own
    # bucket has admitted it (``refund_pre_auth_slot``).
    pre_auth_slot: WindowSlot | None = None
    if api_key is not None:
        pre_auth_slot = await check_pre_auth_rate_limit(context_id)

    # 1b. Resolve optional API-key attribution BEFORE reading context data,
    # so a key bound to a different context cannot leak existence of the
    # URL context via the response shape.
    bound_key = await _resolve_public_attribution(api_key, context_id, db)

    logger.info(
        "public_search_request",
        context_id=context_id,
        **query_log_fields(request.query),  # #1721 (Directory 1.D): no query text
        limit=request.limit,
        has_bound_key=bound_key is not None,
        bound_key_id=bound_key.id if bound_key else None,
        # #3261: how many fields a filter names; never the names or values.
        **({"filter_fields": len(request.filters)} if request.filters else {}),
    )

    # 2. Get context and verify it's public. A soft-deleted context reads as
    # a missing one.
    context = await db.get(Context, context_id)
    if not context or context.deleted_at is not None:
        raise NotFoundException("Context", str(context_id))

    if context.is_public is not True:
        # When the binding row points to a context that the owner has since
        # flipped to is_public=false, we deny here exactly like anonymous —
        # the binding row stays so the owner can re-enable, but access is
        # blocked while the public flag is off.
        raise AuthorizationError("This context is not public")

    # #3035: ``verify_key`` wrote the bound key's throttled ``last_used_at`` in
    # this transaction; without a commit here its row lock would be held
    # through the whole search, and concurrent requests with the same key
    # would queue behind it. A key refused above (attribution, missing or
    # non-public context) is rolled back with the request and keeps its row.
    # ``expire_on_commit=False`` keeps the loaded context usable.
    if bound_key is not None:
        await db.commit()

    # 3. Rate limit dispatch: a public-bound key, or anonymous (#2823: a
    # session cookie does not change the principal on this route).
    # The Workspace fetch is deferred to after this gate so a flood of
    # 429-bound anonymous requests don't burn a DB lookup each. Bound-key
    # path needs the plan tier (so it fetches workspace inline); the
    # anonymous path fetches lazily below, only on requests that survive
    # the bucket.
    workspace: Workspace | None = None
    anonymous_bucket_counted = False
    bound_limit = 0
    # #3035: a bound-key search is recorded for the owner's statistics while
    # recording is on and its plan gives bound keys an allowance (limit 0 is a
    # bound key's plan pause, never recorded: no lookup, no header read).
    # Anonymous searches are never recorded and their header is never read.
    record: SearchRecord = NULL_RECORD
    if bound_key is not None:
        workspace = await db.get(Workspace, context.workspace_id)
        if workspace is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Context workspace not found",
            )
        plan = get_plan_tier(workspace.plan_name or "free")
        bound_limit = plan.bound_public_calls_per_minute
        if public_search_recording_enabled() and bound_limit > 0:
            record = await start_bound_record(
                db,
                context=context,
                started_at=start_time,
                clock_start=started,
                visitor=visitor,
            )
    # The record exists before this ``try``: every exit below offers it once,
    # from the ``finally``; a failure after the answer was built wins.
    try:
        if bound_key is not None:
            # The visitor key is computed first and the raw value dropped.
            record.resolve_visitor()
            counted = await check_bound_key_rate_limit(bound_key.id, bound_limit)
            # #3054: the key verified and its own bucket counted and admitted
            # the request, so it gives back the pre-key slot it took (the
            # pre-key limit protects the key lookup). A request its bucket
            # refused, or one no bucket could count, keeps it.
            if counted is True and pre_auth_slot is not None:
                await refund_pre_auth_slot(pre_auth_slot)
        else:
            # Anonymous shared bucket. Workspace lookup is deferred to step 4
            # below: under abuse, a 429 returns BEFORE any Workspace SELECT.
            anonymous_bucket_counted = await check_public_search_rate_limit(context_id)

        # 4. Resolve workspace lazily if not already fetched above. Required
        # for the embedding-service caller user_id (search_user_id).
        if workspace is None:
            workspace = await db.get(Workspace, context.workspace_id)
            if workspace is None:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Context workspace not found",
                )
        # The context of a soft-deleted workspace reads as missing too (a bound
        # key of one was refused above: its owner holds no live workspace). For
        # an anonymous caller this is decided after the anonymous bucket, where
        # the Workspace row is first read, so past the bucket it answers 429.
        if workspace.deleted_at is not None:
            raise NotFoundException("Context", str(context_id))

        # #1939: anonymous serving pauses when the owner's plan has no public
        # allowance (it fell back to Free) — after the anonymous bucket, so a
        # flood is still refused before this lookup. The bound-key path is
        # already refused on such a plan (zero per-key bucket), so this gate only
        # has to cover anonymous callers.
        if bound_key is None:
            ensure_public_serving_allowed(workspace)

        # #1941: a workspace over its Free capacity pauses search, public reads
        # included. Placed after the rate buckets and on the already-loaded
        # Workspace, so a 429 flood costs no lock read. Order with the plan-pause
        # gate (#1939): plan pause (anonymous) first, then this capacity check.
        # Every caller of this route is an outsider (anonymous or bound key), so
        # it gets the redacted refusal.
        # #3035: a serving gate's refusal leaves no event (public MCP refuses
        # these in its transport, before any call record).
        with record.gate():
            await ensure_not_capacity_locked(db, workspace, outsider=True)
            # #2918: a slot-suspended workspace serves no public read (redacted).
            await ensure_slot_active(db, workspace, user_id=None, outsider=True)

        # #3261: a field filter is checked against the context's schema before
        # the search (an error inside the search block answers 500) and before
        # the budget charge, after the rate bucket: a refused filter counts as
        # a request and is not charged. The schema read here is the one the
        # response reports, so a filtered search reads it once too.
        schema: ResourceSchema | None = None
        schema_loaded = False
        search_filters: dict[str, Any] = {}
        if request.filters:
            if get_active_store() is not None:
                raise SearchFilterRefusedError(
                    "Search filters are not supported on this server",
                    field="filters",
                    reason="filters_not_supported",
                )
            schema = await _load_schema(db, context)
            schema_loaded = True
            search_filters[RESOURCE_FIELDS_FILTER_KEY] = resolve_public_filters(
                request.filters, schema
            )
        # Only the published resource's points compete in the search, so a
        # context's notes cannot take the fetched slots from its documents.
        # The row check after the search (``_filter_results``) still decides
        # what is served. A context without a resource serves nothing and is
        # searched unscoped.
        if context.resource_id is not None:
            search_filters[RESOURCE_SCOPE_FILTER_KEY] = str(context.resource_id)

        # #2805: an anonymous search of a context with a live public MCP
        # publication spends the workspace's public usage budget, like a public
        # tools/call. After the bucket, the plan pause and the capacity check;
        # before the search, so a search that fails afterwards stays counted.
        # Bound keys are never charged.
        if bound_key is None:
            await _charge_public_usage_budget(db, context, bucket_counted=anonymous_bucket_counted)

        # 5. Hoist usage-log attribution + caller id once so the success and
        # error paths below share one definition.
        log_user_id: str = str(bound_key.user_id) if bound_key is not None else "anonymous"
        log_attribution = {
            "context_id": str(context_id),
            "workspace_id": str(context.workspace_id),
            "api_key_id": bound_key.id if bound_key is not None else None,
        }

        search_service = SearchService(db)
        # #3149: validated with the request; None when it carries no weights.
        hybrid_weights = (
            (request.semantic_weight, request.bm25_weight)
            if request.semantic_weight is not None and request.bm25_weight is not None
            else None
        )
        try:
            # Workspace owner's user_id is used as the embedding-service caller so
            # API-key resolution lands on the owner's keys, not the public caller.
            owner_id = workspace.owner_user_id
            search_user_id: str = str(owner_id) if owner_id is not None else "system"

            # #3035: no caller is reranked (bound key, anonymous, session cookie or
            # not). An explicit False: None would follow the context's search
            # config and could rerank.
            degradation: dict[str, Any] = {}
            results = await search_service.hybrid_search(
                query=request.query,
                user_id=search_user_id,
                workspace_id=str(context.workspace_id),
                context_id=str(context_id),
                # #3035: twice the limit, as public MCP fetches, so serving
                # each row once still fills ``limit`` in the common case.
                k=2 * request.limit,
                use_rerank=False,
                search_mode=request.search_mode,
                degradation=degradation,
                timings=timings,
                hybrid_weights=hybrid_weights,
                # The resource scope, and #3261's field filters when asked for.
                **({"filters": search_filters} if search_filters else {}),
            )

            if not schema_loaded:
                schema = await _load_schema(db, context)

            # The hit id is the vector store point id (Qdrant and LanceDB
            # alike); ``_filter_results`` resolves it to its row by the rule
            # public MCP recall uses (#2953).
            hits = [
                _Hit(
                    point_id=_point_uuid(result["id"]),
                    score=result["score"],
                    payload=result.get("payload") or {},
                )
                for result in results
            ]
            # #3035: each row once, only the published resource's live
            # documents, at most ``limit``, each with its public fields only;
            # ``count`` follows, so it can be below ``limit``. A public context
            # without a resource answers none, as public MCP, where only a
            # resource can be published.
            formatted_results, doc_ids, results_dropped = await _filter_results(
                db,
                context=context,
                hits=hits,
                limit=request.limit,
                schema=schema,
                publication=record.publication,
            )
            # #3035: the answer is known; a failure after this still wins.
            record.served(
                degraded=bool(degradation.get("degraded")),
                result_count=len(formatted_results),
                doc_ids=doc_ids,
            )

            # Bound path only: whether this search is recorded, and why its
            # visitor header was ignored (never the value).
            record_fields: dict[str, Any] = (
                {}
                if bound_key is None
                else {"recorded": record.live, "visitor_ignored": record.visitor_ignored}
            )
            response_time_ms = int((utcnow() - start_time).total_seconds() * 1000)
            await log_usage(
                db=db,
                user_id=log_user_id,
                endpoint=f"/api/v1/public/{context_id}/search",
                method="POST",
                status_code=200,
                response_time_ms=response_time_ms,
                **log_attribution,
            )

            logger.info(
                "public_search_completed",
                context_id=context_id,
                result_count=len(formatted_results),
                results_dropped=results_dropped,
                **record_fields,
                has_schema=schema is not None,
                response_time_ms=response_time_ms,
                fusion=timings.fusion,
                **timings.log_fields(),
            )

            # Extract values for type safety (SQLAlchemy Column types need explicit handling)
            ctx_resource_id = context.resource_id
            schema_ver: int | None = int(schema.schema_version) if schema else None  # type: ignore[arg-type]

            return PublicSearchResponse(
                status="success",
                query=request.query,
                results=formatted_results,
                count=len(formatted_results),
                context_id=str(context_id),
                resource_id=str(ctx_resource_id) if ctx_resource_id is not None else None,
                schema_version=schema_ver,
                # #1515: None (omitted from the payload) unless the search degraded.
                degraded=degradation.get("degraded"),
                degraded_reason=degradation.get("reason"),
                hybrid_weights=(
                    RecallHybridWeights(
                        semantic_weight=hybrid_weights[0], bm25_weight=hybrid_weights[1]
                    )
                    if hybrid_weights is not None
                    else None
                ),
            )

        except Exception as e:
            # #3035: the workspace cannot run searches for now. The answer
            # is the bare 503 with no reason or figure; the operator line names
            # the cause (its message carries the figure, so it is not logged).
            cannot_run = isinstance(e, EmbeddingSpendCapExceeded)
            response_time_ms = int((utcnow() - start_time).total_seconds() * 1000)
            await log_usage(
                db=db,
                user_id=log_user_id,
                endpoint=f"/api/v1/public/{context_id}/search",
                method="POST",
                status_code=503 if cannot_run else 500,
                response_time_ms=response_time_ms,
                **log_attribution,
            )

            if cannot_run:
                logger.error(
                    "public_search_failed",
                    context_id=context_id,
                    error_type=type(e).__name__,
                    reason="embedding_spend_cap",
                    fusion=timings.fusion,
                    **timings.log_fields(),
                )
                raise TemporarilyUnavailableError() from None
            logger.error(
                "public_search_failed",
                context_id=context_id,
                error=str(e),
                fusion=timings.fusion,
                **timings.log_fields(),
            )
            # Do not leak the raw exception message to the (potentially
            # anonymous) client — DB / provider / library errors can carry
            # column names, connection strings, file paths, etc. The full
            # message is in the logger.error above for operator triage.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Internal search error",
            ) from e
    except BaseException as exc:
        record.failed(exc)
        raise
    finally:
        record.emit()


# ============================================================================
# Public Context Info Endpoint
# ============================================================================

# The keys of a field definition ``/info`` returns (``FieldDefinition``'s).
_INFO_FIELD_KEYS = (
    "name",
    "type",
    "description",
    "classification",
    "index_hint",
    "unit",
    "enum_values",
    "example",
    "required",
)


def _public_field_definitions(definitions: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The definitions of the fields the schema classifies as public, in schema order.

    ``public_field_names`` decides (a field without a classification is
    public), as for the search results; a definition keeps only the
    ``FieldDefinition`` keys it has. Every other field is left out, definition
    and name alike.
    """
    definitions = [d for d in definitions or [] if isinstance(d, dict)]
    public = public_field_names(definitions)
    return [
        {key: definition[key] for key in _INFO_FIELD_KEYS if key in definition}
        for definition in definitions
        if definition.get("name") in public
    ]


@router.get("/{context_id}/info")
async def get_public_context_info(
    context_id: UUID,
    api_key: str | None = Depends(get_api_key),
    db: AsyncSession = Depends(get_db),
):
    """Get public context metadata and schema information.

    Returns basic information about the public context including:
    - Context name and description
    - Resource schema (if resource-backed): its version and the definitions
      of the fields it classifies as public (``_public_field_definitions``)

    Issue #626: An optional ``Authorization: Bearer <api_key>`` is accepted
    for symmetry with ``/search``. The same IDOR guard applies — a key
    bound to a different context is rejected with 403 — but no rate limit
    or audit attribution is applied here because ``/info`` returns only
    static metadata (no memory contents).

    Args:
        context_id: Context UUID
        api_key: Optional public-bound API key (Issue #626).
        db: Database session

    Returns:
        Public context metadata

    Errors:
        - 401: API key supplied but invalid / expired
        - 403: Context is not public, OR API key is not public-bound, OR
               API key is bound to a different context (CWE-639 IDOR)
        - 404: Context not found
        - 429: The workspace's plan has no public API allowance (#1939), or
               ``RATE-001`` with ``details.reason`` ``pre_auth_limit``
               (requests with ``Authorization`` per context, #3035)
    """
    # Issue #626: pre-auth rate limit + IDOR guard run before context
    # lookup, symmetry with /search. The pre-auth gate protects
    # ``verify_key`` from invalid-key DB-DoS amplification.
    if api_key is not None:
        await check_pre_auth_rate_limit(context_id)
    await _resolve_public_attribution(api_key, context_id, db)

    # Get context (a soft-deleted one reads as missing, as on /search)
    context = await db.get(Context, context_id)
    if not context or context.deleted_at is not None:
        raise NotFoundException("Context", str(context_id))

    if context.is_public is not True:
        raise AuthorizationError("This context is not public")

    # #1939: the context stays public, but serving pauses while the owner's
    # plan has no public allowance — same refusal as /search.
    workspace = await db.get(Workspace, context.workspace_id)
    if workspace is not None:
        if workspace.deleted_at is not None:
            raise NotFoundException("Context", str(context_id))
        ensure_public_serving_allowed(workspace)
        # #2918: nor while the workspace is slot-suspended (redacted, as /search).
        await ensure_slot_active(db, workspace, user_id=None, outsider=True)

    # Load schema if resource-backed.
    schema = (
        await get_latest_schema(db, context.workspace_id, context.resource_id)
        if context.resource_id is not None
        else None
    )

    return {
        "context_id": str(context_id),
        "name": context.name,
        "display_name": context.display_name,
        "description": context.description,
        "is_public": context.is_public,
        "resource_id": context.resource_id,
        "schema": {
            "version": schema.schema_version,
            "field_definitions": _public_field_definitions(schema.field_definitions),
            "updated_at": to_utc_iso(schema.updated_at),
        }
        if schema
        else None,
        "created_at": to_utc_iso(context.created_at),
    }
