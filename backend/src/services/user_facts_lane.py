"""The user facts lane of recall (#3014).

A fact about the user that matters for an answer is often unrelated to the
question in wording ("how do I carry these bags upstairs?" against a knee
injury stated days ago), so the ranked search for the question leaves it out.
When a context's ``user_facts_lane`` switch is on, :meth:`MemoryService.recall`
(for the MCP ``recall`` tool and ``POST /api/v1/memory/recall`` only) runs one
more search over the context's ``fact`` memories with a fixed query and returns
up to :data:`USER_FACTS_ROWS` of them, those not already in ``results``, under
``user_facts``.

#3245: two per-context caps bound what the lane returns. ``user_facts_lane_rows``
(1-20) replaces :data:`USER_FACTS_ROWS` as the number of rows; with
``user_facts_lane_chars`` (500-20000) rows are taken in rank order while their
summary plus the content they ship fits, a row that would pass the cap ships
without its content when its summary still fits, and otherwise the list stops
there (:func:`fit_lane_chars`). Both NULL is the lane as released. The recall
passes them from the search config it loaded at its start
(:func:`stored_lane_caps`), as it passes ``context_mark_off``.

#3068: where the deployment enables the server-side mark
(``services.user_fact_mark``: ``USER_FACT_MARK_MODE=llm`` on the Qdrant
store), the search also reads the rows the server judged to state something
about the user, whatever their ``type``, but only those written by the caller
or an account linked to it (:func:`services.search_service.own_author_ids`).
The ``fact`` arm stays as released (every reader of the context). Postgres is
the authority: a hit whose row is not ``fact`` and carries no valid mark of one
of those authors is dropped (:func:`row_in_lane`). On the embedded LanceDB
store, and with the switch off, the lane reads ``type='fact'`` only.

#3076: where the deployment gates the mark by plan
(``USER_FACT_MARK_REQUIRE_PLAN``), the marked arm is read only while the plan of
the context's workspace has the ``user_fact_mark`` feature
(:func:`_mark_arm_allowed`, one primary-key read per lane recall); otherwise
the lane reads ``type='fact'`` only, and marks stored earlier are kept and not
read.

#3095: where the context's ``user_fact_mark`` setting is ``off``, the lane
reads ``type='fact'`` only, and marks stored earlier are kept and not read.
The recall passes the setting from the search config it loaded at its start
(``context_mark_off``): no statement of its own, no plan read and no author
read.

The lane writes one thing only: the delivery stamp (#3022) of the rows it
returns with content, and only for a caller that ships the response as it is
(``stamp_delivery=True``, the REST route). The MCP tool fits its reply to
``max_chars`` afterwards (lane rows can lose their content there) and stamps
what the fitted reply carries itself. Compared with a normal recall it:

* embeds its fixed query once per embedding provider, model and dimensions (a process-level
  cache, :data:`_QUERY_VECTORS`, over the embedding service's shared cache) and
  writes no llm_call_log row of its own;
* never reranks, so it calls no reranker and checks no plan feature for one;
* hides superseded and folded rows as a normal recall does, but resolves no
  supersede suggestion for its rows;
* records no access (no access counters, no ``last_used_at``, no promotion),
  only stamps ``last_delivered_at`` / ``first_delivered_at`` on the rows that
  carry content, in one lock-ordered ``SKIP LOCKED`` statement of its own that
  never waits (a row another transaction holds is not stamped); runs no
  Hebbian pass (no association or co-activation edge), writes no
  memory access event, no would-deny audit row and no usage row, and adds no
  hint, related tag or explore hint;
* runs in a session of its own, after the recall's transaction is committed,
  within :data:`USER_FACTS_TIMEOUT_SECONDS`. Any error or timeout, the stamp's
  included, is logged once as ``user_facts_lane_failed`` and the recall returns
  without the key (so a row is shipped only when its stamp was written or
  skipped as held). The MCP tool stamps its fitted reply itself, after the
  lane returned: there a failed or timed-out stamp is logged and the reply
  is left as it is.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID

from db.base import isolated_session
from models.memory import SOURCE_TYPE_CONNECTOR, Memory
from models.schemas import MemoryResponse, RecallRequest, RecallResponse
from repositories.memory import MemoryRepository
from utils.event_dates import event_row_kwargs
from utils.logger import get_logger
from utils.observed_at import observed_at_from_details
from utils.recall_projection import content_slice, effective_full
from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY, USER_FACTS_TYPE

if TYPE_CHECKING:
    from services.memory_service import MemoryService

logger = get_logger(__name__)

# The lane's query: fixed, not a setting and not per context.
USER_FACTS_QUERY = (
    "facts about the user: health and physical limits, circumstances, constraints, needs"
)
# The most rows the lane returns.
USER_FACTS_ROWS = 2
# Hits fetched past the rows wanted: superseded or folded versions, rows a
# binding denies and rows already on the page take places in the ranked list
# without becoming rows, so the lane looks further down than it returns.
USER_FACTS_POOL_MARGIN = 10
# The memory type the lane searches (``utils.user_facts_arm.USER_FACTS_TYPE``,
# "fact", imported above). While the marked arm is active, the most page rows
# counted into the pool size (any page row may then be a lane hit).
USER_FACTS_MAX_PAGE_ROWS_COUNTED = 50
# The lane's time limit. Past it the recall returns without ``user_facts``.
USER_FACTS_TIMEOUT_SECONDS = 5.0
# The caller's filters that restrict who or what may be read; they hold in the
# lane. The others (tags, importance, scope, dates, location, cluster, score
# threshold) narrow the question's topic and do not apply to the lane's query.
_ACCESS_FILTER_KEYS = ("trust_tier", "source_type", "source_uri_prefix")

# (embedding provider, model, dimensions) → the vector of USER_FACTS_QUERY. Per process;
# a new worker embeds the query once (a hit in the embedding service's shared
# cache when another worker already did).
_QUERY_VECTORS: dict[tuple[str, str, int], list[float]] = {}


class LaneCaps(NamedTuple):
    """A context's stored lane caps (#3245); ``None`` where no cap is set."""

    rows: int | None
    chars: int | None


def stored_lane_caps(config: object) -> LaneCaps:
    """The lane caps stored on a search config (#3245).

    A value counts only when it is an ``int`` (``bool`` excluded): no row
    (``None``), a NULL column, an object without the attribute and a
    ``MagicMock`` config all read as no cap, so the lane stays as released.
    """

    def cap(name: str) -> int | None:
        value = getattr(config, name, None) if config is not None else None
        return value if type(value) is int else None

    return LaneCaps(rows=cap("user_facts_lane_rows"), chars=cap("user_facts_lane_chars"))


def fit_lane_chars(rows: list[MemoryResponse], chars: int | None) -> list[MemoryResponse]:
    """The lane's rows within ``chars`` characters of memory text (#3245).

    Rows are taken in rank order while ``len(summary) + len(content)`` (the
    content the row ships) fits. A row that would pass the cap ships without
    its content when its summary still fits; otherwise the list stops there.
    ``chars`` of ``None`` returns ``rows`` as they are.
    """
    if chars is None:
        return rows
    kept: list[MemoryResponse] = []
    used = 0
    for row in rows:
        summary = len(row.summary or "")
        cost = summary + len(row.content or "")
        if used + cost <= chars:
            kept.append(row)
            used += cost
            continue
        if row.content is not None and used + summary <= chars:
            kept.append(
                row.model_copy(
                    update={"content": None, "content_truncated": None, "content_next_offset": None}
                )
            )
            used += summary
            continue
        break
    return kept


def lane_applies(
    request: RecallRequest,
    *,
    search_config: Any,
    context_ids: list[UUID] | None,
    selection: bool,
    response: RecallResponse,
) -> bool:
    """Whether the lane runs for this recall (the caller opted in).

    Read from what the recall already holds: the context's search config it
    loaded at the start (no statement of its own) and the request. Skipped
    when the switch is off, the recall spans several contexts, filters by
    ``type`` (it already chose the kind of memory), orders by date (a change
    history, not a ranked page), carries a selection plan (the page is
    chosen by the caller, not ranked), or was served without the semantic arm (a keyword search for the
    fixed query has no meaning).
    """
    if search_config is None or getattr(search_config, "user_facts_lane", False) is not True:
        return False
    if context_ids or selection:
        return False
    if "type" in (request.filters or {}):
        return False
    if request.order != "relevance":
        return False
    return not response.degraded


def lane_filters(
    request: RecallRequest, *, mark_authors: list[str] | None = None
) -> dict[str, Any]:
    """The lane's filters: the caller's access filters and ``type == 'fact'``.

    With ``mark_authors`` (#3068, the mark is active) the type condition is
    replaced by the two arms: ``type == 'fact'``, or a marked row of one of
    those authors (``utils.user_facts_arm.USER_FACTS_ARM_FILTER_KEY``).
    """
    filters = request.filters or {}
    lane = {key: filters[key] for key in _ACCESS_FILTER_KEYS if key in filters}
    if mark_authors:
        lane[USER_FACTS_ARM_FILTER_KEY] = sorted(set(mark_authors))
    else:
        lane["type"] = USER_FACTS_TYPE
    return lane


def row_in_lane(memory: Any, *, mark_authors: list[str] | None) -> bool:
    """Whether a hydrated row belongs in the lane (Postgres decides).

    A ``fact`` row always does. With the marked arm active (``mark_authors``
    set), so does a row whose mark is valid for its current text and that the
    mark would judge at all (``user_fact_mark.mark_counts``) and whose author
    is one of ``mark_authors``: a payload that says ``true`` for a row that is
    not marked, marked for older text, since made a guardrail or a ``time``
    row, or another member's is dropped here.
    """
    if memory.type == USER_FACTS_TYPE:
        return True
    if not mark_authors:
        return False
    from services.user_fact_mark import mark_counts

    return memory.user_id in mark_authors and mark_counts(memory)


def pool_size(
    *, main_facts: int, page_rows: int, mark_active: bool, rows: int = USER_FACTS_ROWS
) -> int:
    """How many hits the lane fetches for ``rows`` rows (#3245: the context's cap).

    Rows of the page may come back here too, so the lane fetches past them
    and past the hits that never become rows. With the marked arm any page
    row may be a lane hit (``response.results`` does not carry the mark), so
    the page rows are counted, up to :data:`USER_FACTS_MAX_PAGE_ROWS_COUNTED`.
    """
    counted = min(page_rows, USER_FACTS_MAX_PAGE_ROWS_COUNTED) if mark_active else main_facts
    return rows + counted + USER_FACTS_POOL_MARGIN


async def attach_user_facts(
    service: MemoryService,
    response: RecallResponse,
    *,
    request: RecallRequest,
    user_id: str,
    context_id: UUID,
    workspace_id: UUID,
    is_shared_context_read: bool,
    content_trusted_only: bool,
    stamp_delivery: bool = True,
    context_mark_off: bool = False,
    rows: int | None = None,
    chars: int | None = None,
) -> RecallResponse:
    """``response`` with ``user_facts`` set, or unchanged when the lane failed.

    Never raises: an error or a timeout is logged once and the recall's own
    response goes back without the key. ``stamp_delivery=False`` (#3022):
    the rows are not stamped here; the caller stamps what its reply carries.
    ``rows`` / ``chars`` (#3245): the context's caps; ``None`` is the lane
    as released.
    """
    # The recall's transaction holds a pooled connection; release it before
    # the lane takes one of its own (read-only here: the recall committed its
    # writes, or made none).
    try:
        await service.db.commit()
        found = await asyncio.wait_for(
            _search(
                service,
                exclude=_page_ids(response),
                main_facts=sum(1 for item in response.results if item.type == USER_FACTS_TYPE),
                page_rows=len(response.results),
                request=request,
                user_id=user_id,
                context_id=context_id,
                workspace_id=workspace_id,
                is_shared_context_read=is_shared_context_read,
                content_trusted_only=content_trusted_only,
                stamp_delivery=stamp_delivery,
                context_mark_off=context_mark_off,
                rows=rows,
                chars=chars,
            ),
            timeout=USER_FACTS_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — the lane never breaks a recall
        logger.warning(
            "user_facts_lane_failed",
            context_id=str(context_id),
            error_class=type(exc).__name__,
        )
        return response
    response.user_facts = found
    return response


def _page_ids(response: RecallResponse) -> set[UUID]:
    """The memories the page already shows: its rows and the older versions
    folded under them (a folded version is not a row of its own anywhere)."""
    ids: set[UUID] = set()
    for item in response.results:
        ids.add(item.memory_id)
        if item.folded is not None:
            ids.update(item.folded.memory_ids)
    return ids


async def _mark_arm_allowed(lane_db: Any, context_id: UUID) -> bool:
    """Whether the lane may read stored marks of this context (#3076).

    With the plan gate off, ``True`` and no query. With it on, whether the plan
    of the context's workspace has the ``user_fact_mark`` feature, read in a
    savepoint; a failed read answers ``False`` (the ``fact`` arm only) with
    one warning and leaves the lane's session usable.
    """
    from services import user_fact_mark_policy

    if not user_fact_mark_policy.mark_gated():
        return True
    try:
        async with lane_db.begin_nested():
            return user_fact_mark_policy.plan_allows_mark(
                await user_fact_mark_policy.context_plan_name(lane_db, context_id)
            )
    except Exception as exc:  # noqa: BLE001 — fail closed: the fact arm only
        logger.warning(
            "user_fact_mark_plan_read_failed",
            context_id=str(context_id),
            error_class=type(exc).__name__,
        )
        return False


async def marked_arm_authors(
    db: Any,
    *,
    user_id: str,
    workspace_id: UUID,
    context_id: UUID,
    context_mark_off: bool,
) -> list[str] | None:
    """The authors of the lane's marked arm for this caller, or ``None``.

    ``None`` (the ``fact`` arm only) unless the deployment runs the mark
    (``mark_enabled``), the context's ``user_fact_mark`` is not off and the
    plan allows reading marks (:func:`_mark_arm_allowed`); otherwise the
    caller and its linked accounts (``own_author_ids``). Read by the lane and
    by ``get_context_info``'s lane size (#3245), so both count what the lane
    reads.
    """
    from services.user_fact_mark import mark_enabled

    if not mark_enabled() or context_mark_off or not await _mark_arm_allowed(db, context_id):
        return None
    from services.search_service import own_author_ids

    return await own_author_ids(db, user_id, workspace_id=workspace_id, context_ids=[context_id])


async def _search(
    service: MemoryService,
    *,
    exclude: set[UUID],
    main_facts: int,
    request: RecallRequest,
    page_rows: int = 0,
    user_id: str,
    context_id: UUID,
    workspace_id: UUID,
    is_shared_context_read: bool,
    content_trusted_only: bool,
    stamp_delivery: bool = True,
    context_mark_off: bool = False,
    rows: int | None = None,
    chars: int | None = None,
) -> list[MemoryResponse]:
    """The lane's search, hydration and rows, in a session of its own.

    ``context_mark_off`` (#3095): the context's ``user_fact_mark`` is off, so
    the marked arm is not read (no plan read, no author read). ``rows`` /
    ``chars`` (#3245): the context's caps (``None``: 2 rows, no character
    cap)."""
    wanted = rows if rows is not None else USER_FACTS_ROWS
    async with isolated_session(service.db) as lane_db:
        mark_authors = await marked_arm_authors(
            lane_db,
            user_id=user_id,
            workspace_id=workspace_id,
            context_id=context_id,
            context_mark_off=context_mark_off,
        )
        filters = lane_filters(request, mark_authors=mark_authors)
        k = pool_size(
            main_facts=main_facts,
            page_rows=page_rows,
            mark_active=mark_authors is not None,
            rows=wanted,
        )
        lane_request = request.model_copy(
            update={"filters": filters, "k": k, "include_superseded": False}
        )
        lane = type(service)(lane_db)
        degradation: dict[str, Any] = {}
        hits = await lane.search_service.hybrid_search(
            query=USER_FACTS_QUERY,
            user_id=user_id,
            workspace_id=str(workspace_id),
            context_id=str(context_id),
            k=k,
            use_rerank=False,
            filters=filters,
            search_mode="hybrid",
            is_shared_context_read=is_shared_context_read,
            degradation=degradation,
            query_vectors=_QUERY_VECTORS,
        )
        if degradation.get("degraded"):
            raise RuntimeError("user facts lane served without the semantic arm")
        if not hits:
            return []
        memories = await lane._recall_hydrate_memories(
            lane_request,
            search_results=hits,
            searched_context_id=str(context_id),
            cluster_memory_ids=None,
        )
        memories = await _binding_filter(lane_db, hits, memories, user_id=user_id)
        shadow_map, contradiction_map = await lane._apply_supersede_shadowing(
            hits, memories, include_superseded=False
        )
        await lane._apply_supersede_fold(
            hits,
            memories,
            include_superseded=False,
            user_id=user_id,
            shadow_map=shadow_map,
            filters=filters,
        )
        picked: list[tuple[dict, Memory]] = []
        seen: set[UUID] = set()
        for hit in hits:
            memory = memories.get(hit["id"])
            if memory is None or memory.id in exclude or memory.id in seen:
                continue
            if not row_in_lane(memory, mark_authors=mark_authors):
                continue
            seen.add(memory.id)
            picked.append((hit, memory))
            if len(picked) == wanted:
                break
        # Content follows the recall's own rule (#2124): none unless the call
        # carries content at all (``full`` of 0 or unset ships none); with a
        # defaulted ``full`` only trusted rows are eligible.
        with_content = effective_full(request.full, request.k) >= 1
        trusted: set[UUID] | None = None
        if (
            picked
            and with_content
            and content_trusted_only
            and (filters.get("trust_tier") != "trusted")
        ):
            trusted = await lane._recall_trusted_context_ids({m.context_id for _, m in picked})
        # #3245: the character cap, before the stamp, so the stamp follows
        # what is shipped.
        lane_rows = fit_lane_chars(
            [
                _row(
                    hit,
                    memory,
                    contradiction_map,
                    with_content=with_content,
                    trusted_context_ids=trusted,
                    shadow_map=shadow_map,
                )
                for hit, memory in picked
            ],
            chars,
        )
        # #3022: the delivery stamp of the rows shipped with content, unless
        # the caller stamps its own reply; no access counter moves. Otherwise
        # the lane wrote nothing.
        delivered = (
            [row.memory_id for row in lane_rows if row.content is not None]
            if stamp_delivery
            else []
        )
        if delivered:
            await MemoryRepository(lane_db).stamp_delivery(delivered)
            await lane_db.commit()
        else:
            await lane_db.rollback()
        return lane_rows


async def _binding_filter(
    db: Any, hits: list[dict], memories: dict[str, Memory], *, user_id: str
) -> dict[str, Memory]:
    """The #1299 per-memory binding filter, without the would-deny audit row.

    ``operation=None`` keeps a shadow-mode binding log-only, so the lane writes
    nothing; an enforcing binding drops the rows it denies, as in recall.
    """
    if not memories:
        return memories
    from services.agent_binding_service import filter_memory_rows_by_binding

    rows = list({m.id: m for m in memories.values()}.values())
    kept, denied = await filter_memory_rows_by_binding(db, rows, operation=None, user_id=user_id)
    if not denied:
        return memories
    kept_ids = {m.id for m in kept}
    hits[:] = [h for h in hits if h["id"] not in memories or memories[h["id"]].id in kept_ids]
    return {key: m for key, m in memories.items() if m.id in kept_ids}


def _row(
    hit: Mapping[str, Any],
    memory: Memory,
    contradiction_map: Mapping[UUID, list[UUID]],
    *,
    with_content: bool,
    trusted_context_ids: set[UUID] | None,
    shadow_map: Mapping[UUID, UUID] | None = None,
) -> MemoryResponse:
    """One lane row: the recall row shape, with its dates and, where the
    recall carries content, its content.

    #3020: the older memory of a link Sleep applied stays in the lane, marked
    with ``superseded_by`` from ``shadow_map`` as a recall row is.

    Content follows recall's rule (#2124): none when the call ships none
    (``with_content`` False); with ``trusted_context_ids`` set (a defaulted
    ``full``), only a row of a trusted context that no connector wrote
    carries it.
    """
    eligible = with_content and (
        trusted_context_ids is None
        or (
            memory.source_type != SOURCE_TYPE_CONNECTOR and memory.context_id in trusted_context_ids
        )
    )
    content: str | None = None
    content_next_offset: int | None = None
    if eligible and memory.content:
        content, content_next_offset = content_slice(memory.content)
    return MemoryResponse(
        memory_id=memory.id,
        summary=memory.summary,
        context_summary=memory.context_summary,
        type=memory.type,
        importance=memory.importance,
        scope=memory.scope,
        created_at=memory.created_at,
        updated_at=memory.updated_at,
        observed_at=observed_at_from_details(memory.details),
        **event_row_kwargs(memory.details),
        client=memory.client,
        tags=memory.tags or [],
        context=memory.context,
        score=hit.get("hybrid_score", hit["score"]),
        source_uri=memory.source_uri,
        source_type=memory.source_type,
        superseded_by=(shadow_map or {}).get(memory.id),
        contradicts=contradiction_map.get(memory.id, []),
        version=memory.version,
        content=content,
        content_truncated=True if content_next_offset is not None else None,
        content_next_offset=content_next_offset,
    )
