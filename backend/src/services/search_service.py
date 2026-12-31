"""Search service for Hybrid Search implementation.

Issue #1 specification:
- Semantic Search (OpenAI Embedding) 60%
- BM25/Full-text (Qdrant Multilingual) 40%
- Reranking (optional) - Issue #105: Multi-provider support (Voyage AI, Cohere)
"""

from __future__ import annotations

from collections.abc import MutableMapping
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import get_settings
from db.qdrant import chunk_points_supported, search_memories_fulltext, search_memories_qdrant
from models.config import CONTEXT_FUSION_VALUES, DEFAULT_BM25_WEIGHT, DEFAULT_SEMANTIC_WEIGHT
from models.llm_call_log import (
    LLM_CALL_LOG_CALL_TYPES,
    LLM_CALL_LOG_CALLERS,
)
from repositories.config_repository import ContextSearchConfigRepository
from services.content_chunk_policy import content_chunks_effective, content_chunks_effective_ids
from services.context_routing import resolve_routing_from_config
from services.embedding_service import EmbeddingService
from services.identity_link_service import linked_user_ids, opens_contexts_as_self
from services.llm_call_log_writer import LLMCallLogWriter
from services.recall_timings import RecallTimings
from services.reranker_service import RERANK_UNSCORED_KEY, RerankerService
from utils.content_chunks import (
    CONTENT_CHUNK_DENSE_MAX_FETCH,
    CONTENT_CHUNK_DENSE_OVERSAMPLE,
    collapse_chunk_hits,
)
from utils.exceptions import ExternalServiceError, OpenAIError, SelfHostedUnreachableError
from utils.hybrid_weights import REQUEST_WEIGHTS_FUSION
from utils.logger import get_logger

logger = get_logger(__name__)

SearchMode = Literal["hybrid", "semantic", "keyword"]

# #2958: ``HYBRID_FUSION=rrf`` — the constant of reciprocal rank fusion. A row
# first in both legs sums 2 / (RRF_K + 1); dividing by that scales the fused
# score into (0, 1], the range the weighted fusion's ``hybrid_score`` has, so
# the response score and the Hebbian clamp keep their meaning.
RRF_K = 60
_RRF_TOP = 2 / (RRF_K + 1)

# #2958: ``HYBRID_FUSION=keyword_floor`` — stamped (True) on every row of a
# hybrid search whose order the keyword floor set and no reranker scored. The
# recall pipeline re-applies the floor (``keyword_floor_order``) after its
# re-sorts when the rows carry it: the last ordering step before the page is
# cut, unless a selection plan is set (it orders after the floor). The floor
# never changes a score.
KEYWORD_FLOOR_KEY = "_keyword_floor"


async def own_author_ids(
    db: AsyncSession,
    user_id: str,
    *,
    workspace_id: UUID,
    context_ids: list[UUID],
) -> list[str]:
    """The authors whose rows count as the caller's own (#1784), sorted.

    ``user_id`` plus the accounts linked to it, but the linked ones only where
    the caller, checked as itself, can open every one of ``context_ids``
    (``opens_contexts_as_self``): a link grants ownership, never membership.
    Otherwise ``[user_id]``. The private-context vector filter of
    :meth:`SearchService.hybrid_search` and the user facts lane's marked arm
    (#3068, in shared and private contexts alike) read the same answer.
    """
    linked = await linked_user_ids(db, user_id)
    if len(linked) > 1 and await opens_contexts_as_self(
        db, user_id, workspace_id=workspace_id, context_ids=context_ids
    ):
        return sorted(linked)
    return [user_id]


def _weight_is(value: object, default: float) -> bool:
    """Whether a stored weight equals ``default`` at two decimal places.

    A missing weight (``None``) or one that is not a number counts as the
    default: the check never raises. ``Decimal('0.60')`` and ``0.6`` agree.
    """
    if value is None or isinstance(value, bool):
        return True
    if not isinstance(value, int | float | Decimal):
        return True
    try:
        return round(float(value), 2) == default
    except (TypeError, ValueError, ArithmeticError):
        return True


def stored_fusion(config: object) -> str:
    """#2980: a context's stored ``fusion`` choice, ``auto`` when absent.

    Anything other than ``auto`` / ``rrf`` / ``weighted`` (a config object
    without the attribute, a test double) reads as ``auto``.
    """
    value = getattr(config, "fusion", None)
    return value if isinstance(value, str) and value in CONTEXT_FUSION_VALUES else "auto"


def resolve_fusion(config: object, deployment: str) -> str:
    """#2980: the fusion a hybrid search over ``config``'s context uses.

    An explicit ``rrf`` / ``weighted`` wins. Otherwise (``auto``, a missing
    attribute, anything else) it is ``weighted`` when the context's weights
    differ from 0.6 / 0.4 (compared at two decimal places), else the
    deployment's ``HYBRID_FUSION`` (``weighted``, ``rrf`` or
    ``keyword_floor``). A config without weights counts as default weights.

    Args:
        config: The context's search config (ORM row or a duck-typed default);
            ``None`` reads as ``auto`` with default weights.
        deployment: ``get_settings().hybrid_fusion``.

    Returns:
        ``"weighted"``, ``"rrf"`` or the deployment value.
    """
    explicit = stored_fusion(config)
    if explicit != "auto":
        return explicit
    if _weight_is(getattr(config, "semantic_weight", None), DEFAULT_SEMANTIC_WEIGHT) and (
        _weight_is(getattr(config, "bm25_weight", None), DEFAULT_BM25_WEIGHT)
    ):
        return deployment
    return "weighted"


def _floor_base_score(row: dict) -> float:
    """The score the recall re-sorts order by: hybrid (or raw) x _rerank_factor."""
    base = row.get("hybrid_score")
    if base is None:
        base = row.get("score") or 0.0
    return float(base) * float(row.get("_rerank_factor", 1.0))


def keyword_floor_order(rows: list[dict]) -> list[dict]:
    """#2958 ``HYBRID_FUSION=keyword_floor``: interleave the keyword leg 1:1.

    The base order is the rows sorted (stably) by their score times the
    ``_rerank_factor`` the reinforce / graph-boost re-sorts stamp: the weighted
    fused order inside ``hybrid_search``, the re-sorted order in recall. The
    rows with a ``keyword_rank``, in that rank's order, are interleaved into it
    1:1, the base first and each memory once, so the j-th of them sits at
    position <= 2j. Only the order changes; no score is touched. Applying it to
    its own output without a re-sort in between gives the same order.

    Args:
        rows: Candidate rows carrying ``keyword_rank`` (None when the keyword
            leg did not return the memory).

    Returns:
        A new list holding the same row dicts in floor order.
    """
    base = sorted(rows, key=_floor_base_score, reverse=True)
    keyword = sorted(
        (row for row in rows if row.get("keyword_rank") is not None),
        key=lambda row: row["keyword_rank"],
    )
    floored: list[dict] = []
    placed: set[int] = set()
    for i in range(max(len(base), len(keyword))):
        for ordered in (base, keyword):
            if i < len(ordered) and id(ordered[i]) not in placed:
                placed.add(id(ordered[i]))
                floored.append(ordered[i])
    return floored


# #475 PR-3: pinned literal values for the llm_call_log row this module emits.
# Module-level singletons with import-time tuple-membership assertions match
# the pattern in ``services/analysis/orchestrator.py:121-129`` — a future
# rename in the model's enum tuples turns into an ImportError here instead of
# a runtime ``ValueError`` on the first recall after deploy. Cheaper than
# indexing into the tuple (fragile to reorder) or repeating the literal at
# every future call site (lets the looser convention ossify).
_RECALL_CALLER = "recall"
_EMBEDDING_CALL_TYPE = "embedding"
assert _RECALL_CALLER in LLM_CALL_LOG_CALLERS
assert _EMBEDDING_CALL_TYPE in LLM_CALL_LOG_CALL_TYPES


class SearchService:
    """Service for Hybrid Search operations."""

    def __init__(self, db: AsyncSession):
        """Initialize search service.

        Args:
            db: Database session
        """
        self.db = db
        self.embedding_service = EmbeddingService(db)
        self.reranker_service = RerankerService(db)  # Issue #105: Cache instance

    async def hybrid_search(
        self,
        query: str,
        user_id: str,
        workspace_id: str,
        context_id: str | list[str],
        k: int = 10,
        use_rerank: bool | None = None,
        filters: dict[str, Any] | None = None,
        search_mode: SearchMode = "hybrid",
        include_vectors: bool = False,
        is_shared_context_read: bool = False,
        degradation: dict[str, Any] | None = None,
        timings: RecallTimings | None = None,
        *,
        search_mode_explicit: bool = True,
        query_vectors: MutableMapping[tuple[str, str, int], list[float]] | None = None,
        hybrid_weights: tuple[float, float] | None = None,
    ) -> list[dict]:
        """Search with configurable mode: hybrid, semantic, or keyword.

        Issue #17: search_mode parameter allows choosing the search strategy.
        Issue #81: context_id can be a single string or list of strings for cross-context recall.

        Modes:
        - hybrid (default): Semantic + BM25 blend with configurable weights.
          When the semantic arm fails, it degrades to BM25 only (#1515).
        - semantic: Vector search only (embedding similarity). A failure
          raises when the caller chose this mode; when the query router chose
          it (``search_mode_explicit=False``) it degrades to BM25 only like
          hybrid (#2960).
        - keyword: BM25 only (Sudachi tokenized, good for hiragana queries)

        Args:
            query: Search query
            user_id: User ID (required)
            workspace_id: Workspace ID (required)
            context_id: Context ID or list of context IDs (Issue #81)
            k: Number of results
            use_rerank: None (omitted) follows the context's search config;
                False forces reranking off; True still requires the context
                to allow it (#1572). ``ENABLE_RERANKING=false`` wins over all.
            filters: Optional filters
            search_mode: Search strategy (hybrid/semantic/keyword)
            include_vectors: Return document embeddings from Qdrant (increases payload size)
            is_shared_context_read: Issue #708 Option A. Set by ``MemoryService.recall``
                when the caller's workspace differs from the context owner's
                workspace AND handler-layer access has already been verified
                (``_resolve_context_for_read``). When True, two things happen:
                (1) the redundant ``is_workspace_member(workspace_id)`` check
                is skipped — under Option A ``workspace_id`` is the SOURCE
                workspace, of which the caller is not necessarily a member,
                but their access via ``ContextMember`` / system_admin / etc.
                was already confirmed upstream; and (2) the Qdrant filter
                drops ``user_id == caller`` so memories authored by source
                workspace members are visible to the cross-workspace reader.
                Single-context and cross-context (``context_ids``) paths both
                honor this flag.
            timings: #1989 out-parameter. When given, the embed / qdrant /
                fulltext / rerank stages are timed into it (``stage()``) and
                ``embed_cache_hit`` is set from the embedding service's
                ``outcome`` (never from the token count). ``rerank_ms`` is kept
                when a provider scored or the rerank failed open, not when
                there was nothing to score or no provider. A degraded embed or
                vector search records its time-to-failure in its own stage.
            search_mode_explicit: #2960 False when the query router chose
                ``search_mode`` (#1212, ``routing_mode='active'`` and no mode
                in the request) rather than the caller. A routed ``semantic``
                lane then degrades to keyword when its arm fails, as hybrid
                does; an explicit ``semantic`` raises. Only
                ``MemoryService.recall`` passes it.
            query_vectors: #3014 a cache of the query's vector by (embedding
                provider, model, dimensions), for a query that never changes (the user
                facts lane's). A hit skips the embedding call; a miss embeds
                once and stores the vector. With a cache the search writes no
                llm_call_log row of its own.
            hybrid_weights: #3149 the request's own ``(semantic_weight,
                bm25_weight)``, validated by the caller. When given, this
                search uses them with the weighted fusion in place of the
                context's weights and fusion; the config is not written.

        Returns:
            List of search results with scores

        Raises:
            ValueError: If search_mode is not hybrid/semantic/keyword
        """
        if search_mode not in ("hybrid", "semantic", "keyword"):
            raise ValueError(f"Invalid search_mode: {search_mode}")

        # Issue #81: Normalize context_id to determine primary config context
        primary_context_id = context_id[0] if isinstance(context_id, list) else context_id

        # Load context search configuration (Issue #130)
        config = await self._get_search_config(primary_context_id)
        # #1572: an omitted use_rerank (None) follows the context config; an
        # explicit bool still ANDs with it (#130). ENABLE_RERANKING=false is the
        # deployment kill switch and wins over both.
        if use_rerank is None:
            effective_use_rerank = bool(config.use_rerank)
        else:
            effective_use_rerank = bool(use_rerank and config.use_rerank)
        if effective_use_rerank and not get_settings().enable_reranking:
            logger.debug("reranking_disabled_by_deployment", context_id=primary_context_id)
            effective_use_rerank = False
        fetch_factor = config.fetch_factor
        # Issue #67: Double fetch size when reranker is active to compensate for
        # content-based BM25 length bias (reranker will re-score and trim)
        if effective_use_rerank:
            fetch_factor = fetch_factor * 2
        fetch_size = min(k * fetch_factor, 200)  # Cap to prevent excessive Qdrant/reranker load
        # #2958 / #2980: the fusion of the two legs, decided once per search
        # from the (primary) context's setting and weights and the deployment's
        # HYBRID_FUSION. Everything below — the merge, the floor mark, the
        # rerank pool, the recall_completed line — follows this value.
        fusion = resolve_fusion(config, get_settings().hybrid_fusion)
        # #3149: weights on the request rank this one search with the weighted
        # fusion (rrf would ignore them); the stored config is only read.
        if hybrid_weights is not None:
            semantic_weight, bm25_weight = hybrid_weights
            fusion = REQUEST_WEIGHTS_FUSION
        else:
            semantic_weight = float(config.semantic_weight)
            bm25_weight = float(config.bm25_weight)
        # #2015: a context with content chunk vectors returns chunk points from
        # the dense arm; several of one memory collapse into one, so that arm
        # oversamples and collapses back to fetch_size. `is True`: a duck-typed
        # default config has no such attribute. #2072: the LanceDB store has no
        # chunk points, so a stored flag there changes nothing.
        # #2103 / #2080: the effective flag — where the deployment gates
        # content chunks by plan, a stored true past the plan's cap reads as
        # off (no extra query for a context with the flag off).
        chunks_supported = chunk_points_supported()
        content_chunks_on = (
            not isinstance(context_id, list)
            and getattr(config, "content_chunks_enabled", False) is True
            and chunks_supported
            and await content_chunks_effective(self.db, primary_context_id, stored=True)
        )
        # #2015 PR 2a: cross-context recall follows each context's own flag,
        # not the primary's: the dense arm returns chunk points of exactly the
        # listed contexts that opted in (a filter, so a leftover chunk of a
        # context whose flag is off never matches).
        chunk_context_ids: list[str] | None = None
        if isinstance(context_id, list):
            chunk_context_ids = (
                await self._chunk_enabled_context_ids(context_id)
                if search_mode != "keyword" and chunks_supported
                else []
            )
            content_chunks_on = bool(chunk_context_ids)

        # Issue #XXX: Team collaboration - workspace membership + context privacy check
        from uuid import UUID

        from services.context_service import ContextService
        from services.permission_service import PermissionService
        from utils.exceptions import AuthorizationError

        # ``is_shared_context`` drives the Qdrant user_id filter:
        #   - True  → drop ``user_id == caller`` (shared context: any member can read)
        #   - False → keep filter (private context: caller sees only their own memories)
        #
        # This value MUST be derived from the context's actual privacy state
        # (``ContextService.is_context_shared``), NOT from #708's
        # ``is_shared_context_read`` cross-workspace flag. Conflating them
        # (loop 1 / loop 5 fix from Copilot) drops the user_id filter for a
        # private context whose creator reads it from a different active
        # workspace — leaking memories authored by other users into a
        # context that was made private after being shared.
        #
        # The two flags are orthogonal:
        #   - ``is_shared_context_read`` (handler-verified cross-workspace) ONLY
        #     bypasses the redundant ``is_workspace_member`` probe below —
        #     handler-layer ``_resolve_context_for_read`` is the authoritative
        #     access check.
        #   - ``is_shared_context`` is derived from privacy state and controls
        #     the Qdrant filter independently.
        #
        # List-context: legacy behavior intentionally skipped the probe and
        # left ``is_shared_context=False`` (Issue #81 conservative default).
        # Under Option A (``is_shared_context_read=True``), we DO probe the
        # primary context so source-workspace shared cross-context recall
        # returns results, while a private primary still applies the filter.
        is_shared_context = False
        should_probe_sharing = not isinstance(context_id, list) or is_shared_context_read
        if should_probe_sharing:
            context_service = ContextService(self.db)
            is_shared_context = await context_service.is_context_shared(UUID(primary_context_id))

        # #1784: in a private context the vector filter matches the author.
        # The caller's own includes what an account linked to it wrote there —
        # but only where the caller, checked as itself, can open the context:
        # a current member of the live workspace whose role or whitelist
        # admits every searched context (the rule of
        # ``resolve_context_for_workspace_read``). The route / handler gate
        # upstream is authoritative; this keeps a link from reaching past a
        # restriction on the caller's own account should a caller skip it.
        owner_ids: list[str] | None = None
        if not is_shared_context:
            own = await own_author_ids(
                self.db,
                user_id,
                workspace_id=UUID(workspace_id),
                context_ids=[
                    UUID(cid)
                    for cid in (context_id if isinstance(context_id, list) else [context_id])
                ],
            )
            if len(own) > 1:
                owner_ids = own

        # Redundant workspace-membership probe — only runs for single-context
        # same-workspace reads of a shared context. Under
        # ``is_shared_context_read=True`` the handler already verified access,
        # so this would just block legitimate cross-workspace callers
        # (system_admin, ContextMember-only). List paths skip it too —
        # source-workspace access has already been verified by the handler.
        if is_shared_context and not is_shared_context_read and not isinstance(context_id, list):
            perm_service = PermissionService(self.db)
            is_member = await perm_service.is_workspace_member(user_id, UUID(workspace_id))
            if not is_member:
                raise AuthorizationError(f"Access denied: not a member of workspace {workspace_id}")

        logger.debug(
            "context_access_check",
            context_id=str(context_id),
            is_shared=is_shared_context,
            workspace_verified=is_shared_context,
        )

        # Issue #163: Normalize query for consistent search
        # NFKC: "ｶﾀｶﾅ" (half-width) → "カタカナ" (full-width)
        # NFC: か + ゛ → が (composed form)
        from utils.text import detect_symbol_density, normalize_for_search

        normalized_query = normalize_for_search(query) or query

        # Log symbol-heavy queries for potential weight tuning
        if detect_symbol_density(normalized_query):
            logger.debug(
                "high_symbol_density_detected",
                query=query[:50],
                normalized=normalized_query[:50],
            )

        logger.debug(
            "hybrid_search_config",
            context_id=context_id,
            semantic_weight=semantic_weight,
            bm25_weight=bm25_weight,
            request_weights=hybrid_weights is not None,
            fetch_factor=config.fetch_factor,
            fetch_size=fetch_size,
            fusion=fusion,
            query_normalized=query != normalized_query,
        )

        # Resolve per-context routing (#341: shared helper).
        # Reuse the config already loaded by _get_search_config to avoid a
        # second SELECT on the same ContextSearchConfig row.
        routing_config = config if hasattr(config, "context_id") else None
        collection, embed_svc = resolve_routing_from_config(
            self.db, routing_config, default_service=self.embedding_service
        )

        semantic_results: list[dict] = []
        fulltext_results: list[dict] = []

        # The mode actually served. It diverges from search_mode only when
        # the semantic arm fails and a hybrid search (#1515) or a semantic
        # lane the query router chose (#2960) degrades to keyword-only.
        effective_search_mode: SearchMode = search_mode
        if timings is None:
            timings = RecallTimings()  # discarded; keeps the stage blocks unconditional
        timings.fusion = fusion

        if search_mode in ("hybrid", "semantic"):
            try:
                logger.debug(
                    "semantic_search_starting", query=normalized_query[:50], fetch_size=fetch_size
                )
                # #475 PR-3: capture token usage so we can attribute embedding
                # cost via llm_call_log. ``embed_svc`` may be a context-specific
                # service returned by ``resolve_routing_from_config`` above
                # (different model than ``self.embedding_service``) — read
                # provider/model from it directly so multi-tenant pricing
                # routes correctly.
                # #708 loop 7: under Option A (is_shared_context_read=True), this
                # call MUST use a BYOK key — no OPENAI_API_KEY env fallback —
                # otherwise a TOCTOU race between the preflight ``has_byok_key``
                # probe in ``MemoryService.recall`` and this resolution could
                # silently route to the uncapped platform key.
                embed_outcome: dict[str, Any] = {}
                vector_key = (
                    str(embed_svc.provider),
                    str(embed_svc.model),
                    int(embed_svc.dimensions),
                )
                try:
                    with timings.stage("embed"):
                        cached_vector = (
                            query_vectors.get(vector_key) if query_vectors is not None else None
                        )
                        if cached_vector is not None:
                            query_vector, embedding_tokens = cached_vector, 0
                            embed_outcome["cache_hit"] = True
                        else:
                            query_vector, embedding_tokens = await embed_svc.embed_with_usage(
                                normalized_query,
                                user_id,
                                context_id=primary_context_id,
                                workspace_id=workspace_id,
                                disallow_env_fallback=is_shared_context_read,
                                outcome=embed_outcome,
                            )
                            if query_vectors is not None:
                                query_vectors[vector_key] = query_vector
                finally:
                    # The service says whether the vector came from the cache;
                    # the token count cannot (providers without usage
                    # accounting, e.g. Ollama, report 0 for a cold embed too).
                    # Read it on failure as well: a provider call that raised
                    # was a miss, and the slowest embeds are those.
                    timings.embed_cache_hit = embed_outcome.get("cache_hit")
                if embedding_tokens > 0 and query_vectors is None:
                    # Cache hits return 0 tokens and intentionally produce no
                    # llm_call_log row (B1 pin) — the table is "API was
                    # called" event log, not cache analytics. fail_on_error
                    # is False so a writer flake never breaks recall.
                    #
                    # Issue #709: ``paid_by`` is resolved from the actual key
                    # source rather than the legacy hardcoded ``"platform"``.
                    writer = LLMCallLogWriter(self.db)
                    await writer.record(
                        caller=_RECALL_CALLER,
                        call_type=_EMBEDDING_CALL_TYPE,
                        provider=embed_svc.provider,
                        model=embed_svc.model,
                        user_id=user_id,
                        workspace_id=workspace_id,
                        context_id=primary_context_id,
                        embedding_tokens=embedding_tokens,
                        # #708 loop 4: thread context_id so paid_by reflects the
                        # actual key ``_get_user_api_key`` selected for THIS context.
                        # Without it, env-fallback calls on a context whose workspace
                        # has BYOK scoped to a DIFFERENT context would be falsely
                        # logged as "byok" — corrupts cost-grade attribution (#524).
                        paid_by=await embed_svc.resolve_paid_by(
                            workspace_id, context_id=primary_context_id
                        ),
                        fail_on_error=False,
                    )
                with timings.stage("qdrant"):
                    chunk_kwargs: dict[str, Any] = (
                        {
                            "include_chunks": (
                                chunk_context_ids if chunk_context_ids is not None else True
                            )
                        }
                        if content_chunks_on
                        else {}
                    )
                    semantic_results = await search_memories_qdrant(
                        user_id=user_id,
                        query_vector=query_vector,
                        workspace_id=workspace_id,
                        context_id=context_id,
                        limit=(
                            min(
                                fetch_size * CONTENT_CHUNK_DENSE_OVERSAMPLE,
                                CONTENT_CHUNK_DENSE_MAX_FETCH,
                            )
                            if content_chunks_on
                            else fetch_size
                        ),
                        filters=filters,
                        is_shared_context=is_shared_context,
                        collection_name=collection,
                        include_vectors=include_vectors,
                        owner_ids=owner_ids,
                        **chunk_kwargs,
                    )
                    if content_chunks_on:
                        dense_hits = len(semantic_results)
                        semantic_results = collapse_chunk_hits(semantic_results)[:fetch_size]
                        logger.debug(
                            "content_chunks_collapsed",
                            context_id=str(primary_context_id),
                            dense_hits=dense_hits,
                            collapsed_memories=len(semantic_results),
                        )
            except (ExternalServiceError, SelfHostedUnreachableError) as exc:
                # The semantic arm is down (embedding provider, vector store,
                # or a self-hosted inference server that cannot be reached,
                # #2957). A hybrid search, and a semantic lane the query
                # router chose because the caller named no mode (#2960), can
                # still answer from BM25, so degrade instead of failing the
                # whole request — but record it, because keyword-only hits
                # carry no raw cosine and their confidence is therefore
                # computed on a different basis.
                #
                # Only the unreachable subclass of ConfigurationError degrades:
                # a server that answered and refused (401/403), a missing key
                # and every other ConfigurationError keep raising CFG-001.
                #
                # A "semantic" search the caller asked for explicitly has no
                # arm to fall back to: returning BM25 hits there would answer
                # a different question than the caller asked, so it re-raises.
                if search_mode == "semantic" and search_mode_explicit:
                    raise
                if isinstance(exc, SelfHostedUnreachableError):
                    reason = "embedding_unavailable"
                    # The message names the configured base URL: log the
                    # class only (same shape as ``rerank_failed_open``).
                    logger.warning(
                        "recall_degraded_to_keyword",
                        reason=reason,
                        error_class=type(exc).__name__,
                        context_id=str(primary_context_id),
                    )
                    detail = "self-hosted inference server unreachable"
                else:
                    reason = (
                        "embedding_unavailable"
                        if isinstance(exc, OpenAIError)
                        else "vector_search_unavailable"
                    )
                    logger.warning(
                        "recall_degraded_to_keyword",
                        reason=reason,
                        error=str(exc),
                        context_id=str(primary_context_id),
                    )
                    detail = str(exc)
                semantic_results = []
                effective_search_mode = "keyword"
                if degradation is not None:
                    degradation["degraded"] = True
                    degradation["reason"] = reason
                    degradation["detail"] = detail

        # effective_search_mode, not search_mode: a semantic lane that just
        # degraded (#2960) has to run the keyword arm it now answers from,
        # while a healthy semantic search still runs none.
        if effective_search_mode in ("hybrid", "keyword"):
            logger.debug(
                "fulltext_search_starting", query=normalized_query[:50], fetch_size=fetch_size
            )
            with timings.stage("fulltext"):
                fulltext_results = await search_memories_fulltext(
                    user_id=user_id,
                    query=normalized_query,
                    workspace_id=workspace_id,
                    context_id=context_id,
                    limit=fetch_size,
                    filters=filters,
                    is_shared_context=is_shared_context,
                    collection_name=collection,
                    owner_ids=owner_ids,
                )

        # Merge results based on the mode actually served. That is
        # effective_search_mode, not search_mode: a hybrid search whose
        # semantic arm failed merges as keyword-only rather than blending an
        # empty vector side into every score (#1515).
        if effective_search_mode == "semantic":
            # Issue #1052: expose the raw cosine under the same key the hybrid path
            # uses so recall()'s confidence reads absolute match strength uniformly
            # across modes (semantic-only results already carry raw cosine in score).
            merged_results = [{**r, "semantic_score_raw": r.get("score")} for r in semantic_results]
        elif effective_search_mode == "keyword":
            merged_results = fulltext_results
        else:
            merged_results = self._merge_results(
                semantic_results,
                fulltext_results,
                semantic_weight=semantic_weight,
                keyword_weight=bm25_weight,
            )
            # #2958: HYBRID_FUSION. ``weighted`` (the default) keeps the list
            # above as it is; ``rrf`` re-scores it from the legs' ranks.
            if fusion == "rrf":
                merged_results = self._fuse_rrf(merged_results, semantic_results, fulltext_results)
        # #2958: every row carries its 1-based rank in each leg (None when that
        # leg did not return it), whatever the mode, so recall_completed can
        # log where the page came from (and the keyword floor can order by it).
        self._stamp_leg_ranks(merged_results, semantic_results, fulltext_results)
        # #2958: ``keyword_floor`` orders the weighted list with the keyword
        # leg interleaved 1:1; the weighted scores stay as they are.
        keyword_floor = effective_search_mode == "hybrid" and fusion == "keyword_floor"
        if keyword_floor:
            merged_results = keyword_floor_order(merged_results)

        # 4. Reranking (optional) - Issue #105: Multi-provider support (Voyage AI, Cohere)
        # Issue #130 / #1572: effective flag resolved above (caller vs context
        # config vs ENABLE_RERANKING).
        # Issue #149: Check plan tier feature access
        if effective_use_rerank:
            # Check if workspace's plan tier allows reranking. No workspace_id
            # (dev mode?) → allow.
            plan_allows = True
            if workspace_id:
                from services.quota_service import QuotaService

                quota_service = QuotaService(self.db)
                can_rerank, error = await quota_service.check_feature_access(
                    workspace_id, "reranking", raise_on_denied=False
                )

                if not can_rerank:
                    plan_allows = False
                    logger.info(
                        "reranking_disabled_by_plan_tier",
                        workspace_id=str(workspace_id),
                        reason=error,
                    )
                    # Graceful degradation: Continue without reranking

            if plan_allows:
                rerank_outcome: dict[str, Any] = {}
                # #2958: with rrf / keyword_floor the pool is drawn from both
                # legs, so a keyword hit the fusion ranks low still reaches the
                # reranker; ``weighted`` keeps today's cut of the merged list.
                # Only the two named modes: any other value (a test double's
                # settings, say) keeps today's pool.
                both_legs_pool = effective_search_mode == "hybrid" and fusion in (
                    "rrf",
                    "keyword_floor",
                )
                candidates = (
                    self._rerank_pool(merged_results, fulltext_results, fetch_size)
                    if both_legs_pool
                    else merged_results[:fetch_size]  # Dynamic fetch size (#130)
                )
                try:
                    with timings.stage("rerank"):
                        reranked = await self.reranker_service.rerank(
                            query=query,
                            candidates=candidates,
                            user_id=user_id,
                            k=k,
                            context_id=primary_context_id,
                            workspace_id=workspace_id,  # NEW: Issue #146
                            outcome=rerank_outcome,
                            # #3393: a key-based reranker needs every one.
                            context_ids=context_id if isinstance(context_id, list) else None,
                        )
                    # A pool drawn from both legs is not a prefix of the fused
                    # list: when nothing was scored (no provider) the page comes
                    # from the full fused list, as a failed rerank's does.
                    if rerank_outcome.get("scored") or not both_legs_pool:
                        merged_results = reranked
                    if rerank_outcome.get("scored"):
                        logger.debug("reranking_completed", results=len(merged_results))
                    else:
                        # Nothing to score or no active provider: no rerank to
                        # report (#1989 rerank_ms means one ran). A rerank that
                        # raised keeps its time-to-failure, like a failed embed.
                        timings.discard("rerank")
                except Exception as e:
                    # Fail open to the un-reranked hybrid results — never fail
                    # the recall. ``rerank_failed_open`` is the stable event
                    # operators alert on (#1572; same shape as
                    # ``quota_check_failed_open`` in api/middleware/rate_limit.py).
                    logger.warning(
                        "rerank_failed_open",
                        provider=getattr(config, "reranker_provider", None),
                        # No str(e): an httpx message embeds the request URL,
                        # which may carry a provider's credentials (#2033).
                        error_class=type(e).__name__,
                        status_code=(
                            e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
                        ),
                        context_id=primary_context_id,
                        workspace_id=str(workspace_id) if workspace_id else None,
                    )
        elif not config.use_rerank:
            logger.debug("reranking_disabled_by_config", context_id=primary_context_id)

        # #2958: a reranker that scored the list sets the final order; without
        # one the rows tell recall to re-apply the floor after its re-sorts.
        if keyword_floor and not any(
            "rerank_score" in row or row.get(RERANK_UNSCORED_KEY) for row in merged_results
        ):
            for row in merged_results:
                row[KEYWORD_FLOOR_KEY] = True

        # Return top k results
        return merged_results[:k]

    def _merge_results(
        self,
        semantic_results: list[dict],
        keyword_results: list[dict],
        semantic_weight: float = 0.6,
        keyword_weight: float = 0.4,
    ) -> list[dict]:
        """Merge semantic and keyword search results.

        Args:
            semantic_results: Semantic search results
            keyword_results: Keyword search results
            semantic_weight: Weight for semantic scores (default: 0.6)
            keyword_weight: Weight for keyword scores (default: 0.4)

        Returns:
            Merged and sorted results
        """
        # ====================================================================
        # BUG FIX #83-3: Zero division protection
        # ====================================================================
        # Problem: max(r["score"] for r in results) raises ValueError if results
        #          is empty list (no __bool__ check before max()).
        #
        # Solution: Add explicit empty check before calling max().
        #
        # Impact: Prevents crash when one search mode returns no results.
        # ====================================================================

        # Normalize scores to 0-1 range
        def normalize(results):
            # Early return for empty results
            if not results:
                return []

            max_score = max(r["score"] for r in results)
            if max_score == 0:
                return results

            return [{**r, "score": r["score"] / max_score} for r in results]

        # Issue #1052: preserve the RAW (pre-normalization) semantic cosine per
        # memory. ``normalize`` rescales every arm's top hit to 1.0, which erases
        # the absolute match strength that recall-confidence absence detection
        # relies on (a perfect match and an off-topic "least-bad" hit both
        # normalize to 1.0). Carry the raw cosine forward under a dedicated key so
        # MemoryService._compute_recall_confidence can read it; ranking still uses
        # the normalized hybrid_score, so this is annotation-only.
        raw_semantic = {r["id"]: r["score"] for r in semantic_results}

        semantic_norm = normalize(semantic_results)
        keyword_norm = normalize(keyword_results)

        # Merge by memory_id
        merged = {}

        for result in semantic_norm:
            memory_id = result["id"]
            merged[memory_id] = {
                **result,
                "semantic_score": result["score"],
                "keyword_score": 0.0,
                "hybrid_score": result["score"] * semantic_weight,
                "semantic_score_raw": raw_semantic.get(memory_id),
            }

        for result in keyword_norm:
            memory_id = result["id"]
            if memory_id in merged:
                merged[memory_id]["keyword_score"] = result["score"]
                merged[memory_id]["hybrid_score"] += result["score"] * keyword_weight
            else:
                merged[memory_id] = {
                    **result,
                    "semantic_score": 0.0,
                    "keyword_score": result["score"],
                    "hybrid_score": result["score"] * keyword_weight,
                    # Keyword-only hit: no semantic cosine to report.
                    "semantic_score_raw": None,
                }

        # Sort by hybrid_score
        sorted_results = sorted(merged.values(), key=lambda x: x["hybrid_score"], reverse=True)

        return sorted_results

    @staticmethod
    def _leg_ranks(results: list[dict]) -> dict[str, int]:
        """1-based rank of each memory in one leg's list (first occurrence)."""
        ranks: dict[str, int] = {}
        for row in results:
            if row["id"] not in ranks:
                ranks[row["id"]] = len(ranks) + 1
        return ranks

    @classmethod
    def _stamp_leg_ranks(
        cls, rows: list[dict], semantic_results: list[dict], keyword_results: list[dict]
    ) -> None:
        """#2958: set ``semantic_rank`` / ``keyword_rank`` on every row in place.

        A leg that did not run, or did not return the memory, gives None.
        """
        semantic = cls._leg_ranks(semantic_results)
        keyword = cls._leg_ranks(keyword_results)
        for row in rows:
            row["semantic_rank"] = semantic.get(row["id"])
            row["keyword_rank"] = keyword.get(row["id"])

    @classmethod
    def _fuse_rrf(
        cls, merged: list[dict], semantic_results: list[dict], keyword_results: list[dict]
    ) -> list[dict]:
        """#2958 ``HYBRID_FUSION=rrf``: reciprocal rank fusion of the two legs.

        ``merged`` is ``_merge_results``' list (one row per memory, every
        field kept: ``score``, the leg scores, ``semantic_score_raw``). Each
        row's ``hybrid_score`` becomes ``sum(1 / (RRF_K + rank))`` over the
        legs that returned it, divided by ``2 / (RRF_K + 1)`` so a row first
        in both legs scores 1.0 and every score lies in (0, 1]. The context's
        semantic/bm25 weights play no part; ties keep the weighted order.
        """
        semantic = cls._leg_ranks(semantic_results)
        keyword = cls._leg_ranks(keyword_results)
        for row in merged:
            total = 0.0
            for ranks in (semantic, keyword):
                rank = ranks.get(row["id"])
                if rank is not None:
                    total += 1 / (RRF_K + rank)
            row["hybrid_score"] = min(total / _RRF_TOP, 1.0)
        return sorted(merged, key=lambda r: r["hybrid_score"], reverse=True)

    @classmethod
    def _rerank_pool(
        cls,
        fused: list[dict],
        keyword_results: list[dict],
        fetch_size: int,
    ) -> list[dict]:
        """#2958: the rerank pool of ``rrf`` / ``keyword_floor``.

        The head of the fused order (its first half of ``fetch_size``, rounded
        up), then the keyword leg's top rows not yet in (the rest of
        ``fetch_size``), then filled from the fused order, returned in the
        fused order. The head keeps a memory the fusion ranks first even when
        it sits outside the top of each leg; the keyword rows let a keyword hit
        the fusion ranks low reach the reranker. Never more than
        ``fetch_size`` rows, as under ``weighted``.
        """
        head = (fetch_size + 1) // 2
        chosen = {row["id"] for row in fused[:head]}
        for memory_id in list(cls._leg_ranks(keyword_results))[: fetch_size - head]:
            chosen.add(memory_id)
        for row in fused:
            if len(chosen) >= fetch_size:
                break
            chosen.add(row["id"])
        return [row for row in fused if row["id"] in chosen]

    async def _chunk_enabled_context_ids(self, context_ids: list[str]) -> list[str]:
        """Those of ``context_ids`` whose content chunks are active (#2015 PR 2a, #2103).

        One SELECT (``content_chunks_effective_ids``: the flag, and where the
        deployment gates by plan, each context's rank under its plan's cap),
        in a savepoint: a failed lookup answers ``[]`` (summary points only,
        the safe side) and leaves the request's transaction usable for the
        rest of the recall. Returned in the caller's spelling and order (the
        vector filter matches them against the payload as given).
        """
        wanted: dict[UUID, str] = {}
        for cid in context_ids:
            try:
                wanted.setdefault(UUID(str(cid)), cid)
            except ValueError:
                continue
        if not wanted:
            return []
        try:
            async with self.db.begin_nested():
                enabled = await content_chunks_effective_ids(self.db, list(wanted))
        except Exception as e:  # noqa: BLE001 — fail closed: no chunk points
            logger.warning("content_chunks_flags_load_failed", error_class=type(e).__name__)
            return []
        return [cid for key, cid in wanted.items() if key in enabled]

    async def _get_search_config(self, context_id: str | None) -> Any:
        """Load search configuration from database.

        Issue #130: Context-scoped search configuration.

        Args:
            context_id: Context ID (string format)

        Returns:
            ProjectSearchConfig object (from DB or defaults)
        """
        if not context_id:
            # Return default config if no project
            logger.debug("search_config_using_defaults", reason="no_context_id")
            return type(
                "DefaultConfig",
                (),
                {
                    "semantic_weight": 0.6,
                    "bm25_weight": 0.4,
                    "fetch_factor": 5,
                    "use_rerank": False,
                },
            )()

        # Load config from database
        try:
            repo = ContextSearchConfigRepository(self.db)
            config = await repo.create_or_get(UUID(context_id))
            logger.debug(
                "search_config_loaded",
                context_id=context_id,
                semantic_weight=float(config.semantic_weight),
                bm25_weight=float(config.bm25_weight),
                fetch_factor=config.fetch_factor,
                use_rerank=config.use_rerank,
            )
            return config
        except Exception as e:
            logger.warning(
                "search_config_load_failed",
                context_id=context_id,
                error=str(e),
                fallback="defaults",
            )
            # Return defaults on error
            return type(
                "DefaultConfig",
                (),
                {
                    "semantic_weight": 0.6,
                    "bm25_weight": 0.4,
                    "fetch_factor": 5,
                    "use_rerank": False,
                },
            )()
