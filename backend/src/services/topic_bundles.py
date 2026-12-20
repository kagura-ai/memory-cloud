"""Topic bundles: the read side of the experimental Sleep job 3 (#3245).

Sleep's ``topic_bundle`` phase (:mod:`services.sleep.topic_bundle`) groups a
seed memory with its vector neighbours and stores ids and digests only, in
``sleep_topic_bundles`` and ``sleep_topic_bundle_members``. This module holds
what reads them:

* :func:`bundle_is_current` / :func:`current_bundle_ids`: whether a bundle
  may be served, checked in the statement that reads it. A bundle is current only while every member is
  live, in the bundle's context, written by the seed's author, not
  suppressed by an erasure, embedded (``embedding_status = 'success'``) from
  the text the bundle saw (``embedded_text_digest``), superseded or not as it
  was, and while no member row is missing. An edit (which sets the status to
  ``pending`` in its own transaction), a forget, a hard delete, a
  supersession, a member whose author changed, a dedup merge or an erasure
  therefore stops delivery at once, with no hook in any write path. So does
  a Sleep retype (a lane pick, eviction or withdrawal) until the embedding
  sweep has re-embedded the row: it changes no text but sets ``pending`` so
  the vector payload follows the type (``lane_picks._requeue_values``); the
  bundle is current again once that ends ``success`` (same digest), and a
  member whose re-embed fails for good is left out at the next repair. The
  next Sleep pass repairs the bundle. A
  creator transfer (``cli/transfer_context_creator.py``) moves every row of
  the old creator, the seed included, so the bundle stays current and is
  served to the new creator, whose memories it now lists.
* :func:`render_bundle`: the bundle as a recall shows it, rendered from the
  live rows (never from stored text): items in date order with their memory
  id, type and the head of their current summary, at most
  :data:`TOPIC_BUNDLE_MAX_CHARS` characters (the oldest items go first).
* :func:`attach_topic_bundle`: one bundle for a recall, where the context's
  ``sleep_topic_bundles`` switch and the deployment switch are on, and only
  for the person's own credential (:func:`bundle_applies`).
* :func:`list_bundles` / :func:`bundle_stats`: the bundles of one author in
  a context, for ``GET /contexts/{id}/topic-bundles`` and get_context_info.
  The listing shows every member that is still live there (no character
  cap), and no member that was forgotten, suppressed by an erasure, moved
  out or written by someone else since.
* :func:`erase_subject_bundles`: the erasure and user-deletion step.

A bundle is derived data: it is no ``memories`` row, so no count, quota,
list or export moves, and reading one moves no access counter and no
delivery stamp.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import and_, delete, exists, func, not_, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from models.memory import EDGE_TYPE_SUPERSEDES, Memory, NeuralMemoryEdge
from models.sleep import SleepAction, SleepReport, SleepTopicBundle, SleepTopicBundleMember
from utils.logger import get_logger
from utils.response_budget import json_chars

if TYPE_CHECKING:
    from models.schemas import RecallRequest, RecallResponse
    from services.memory_service import MemoryService

logger = get_logger(__name__)

# The ``type`` a bundle carries in a reply: it is not a memory.
TOPIC_BUNDLE_TYPE = "topic_bundle"
# The Sleep phase that writes bundles (its action types are in
# ``services.sleep.topic_bundle``).
TOPIC_BUNDLE_PHASE = "topic_bundle"
# Characters of one bundle in a reply (its JSON form); over it the oldest
# items are dropped first and the bundle says ``truncated``.
TOPIC_BUNDLE_MAX_CHARS = 2000
# Characters of a member's summary shown in a bundle item.
TOPIC_BUNDLE_SUMMARY_CHARS = 200
# The bundle step's time limit in a recall; past it the recall returns
# without the key.
TOPIC_BUNDLE_TIMEOUT_SECONDS = 2.0
# A recall request's filter keys that do not narrow its page: the REST route
# carries the context there. Any other key skips the bundle.
_NEUTRAL_FILTER_KEYS = frozenset({"context_id"})
# The most bundles one listing page returns.
TOPIC_BUNDLE_LIST_MAX = 50


def superseded_clause(memory_id: Any) -> ColumnElement[bool]:
    """Whether a live memory supersedes ``memory_id`` (a column or a value).

    A ``supersedes`` edge (src = the newer memory, dst = the older one) whose
    newer memory is not deleted, whoever wrote it and whether or not it hides
    the older memory in recall (a link Sleep applied keeps it visible, marked
    with ``superseded_by``).
    """
    newer = aliased(Memory)
    return exists().where(
        NeuralMemoryEdge.dst_id == memory_id,
        NeuralMemoryEdge.edge_type == EDGE_TYPE_SUPERSEDES,
        newer.id == NeuralMemoryEdge.src_id,
        newer.deleted_at.is_(None),
    )


def bundle_author_clause(user_ids: Sequence[str]) -> ColumnElement[bool]:
    """Bundles whose seed one of ``user_ids`` wrote (the author is the seed's)."""
    return SleepTopicBundle.seed_memory_id.in_(
        select(Memory.id).where(Memory.user_id.in_(list(user_ids)))
    )


def _member_is_current() -> ColumnElement[bool]:
    """The member row still describes its memory (``Memory`` joined, seed aliased)."""
    return and_(
        Memory.deleted_at.is_(None),
        Memory.context_id == SleepTopicBundle.context_id,
        Memory.embedding_suppressed_at.is_(None),
        Memory.embedding_status == "success",
        Memory.embedded_text_digest == SleepTopicBundleMember.text_digest,
        superseded_clause(Memory.id) == SleepTopicBundleMember.was_superseded,
    )


def bundle_is_current() -> ColumnElement[bool]:
    """Whether the ``SleepTopicBundle`` row of the enclosing query may be served now.

    A correlated predicate, so a caller names its bundles by a predicate of
    their own (a context and an author) and never passes an id list, whose
    size would be bounded by nothing. Current: the member rows found equal
    ``member_count`` (a member's hard delete removes its row), the seed row
    exists, and every member is live, in the bundle's context, written by the
    seed's author, not suppressed by an erasure, embedded from the stored
    digest and superseded exactly as it was.
    """
    seed = aliased(Memory)
    member_rows = (
        select(func.count())
        .select_from(SleepTopicBundleMember)
        .where(SleepTopicBundleMember.bundle_id == SleepTopicBundle.id)
        .scalar_subquery()
    )
    # Two levels below the bundle's query: correlated to it by name, as
    # automatic correlation reaches only the enclosing statement (the seed's).
    stale_member = (
        exists()
        .where(
            SleepTopicBundleMember.bundle_id == SleepTopicBundle.id,
            Memory.id == SleepTopicBundleMember.memory_id,
            or_(not_(_member_is_current()), Memory.user_id != seed.user_id),
        )
        .correlate(SleepTopicBundle, seed)
    )
    return and_(
        member_rows == SleepTopicBundle.member_count,
        exists().where(seed.id == SleepTopicBundle.seed_memory_id, not_(stale_member)),
    )


# Bundle ids per statement in :func:`current_bundle_ids` (asyncpg takes at
# most 32,767 bound arguments in one statement).
_BUNDLE_ID_CHUNK = 1000


async def current_bundle_ids(db: Any, bundle_ids: Iterable[UUID]) -> set[UUID]:
    """The bundles of ``bundle_ids`` that may be served now (:func:`bundle_is_current`).

    For a short list a caller holds (one recall's bundle, a listing page);
    checked :data:`_BUNDLE_ID_CHUNK` ids per statement, so no list is too
    long. A caller that means every bundle of a context or an author uses
    :func:`bundle_is_current` in its own statement instead.
    """
    ids = list(dict.fromkeys(bundle_ids))
    current: set[UUID] = set()
    for start in range(0, len(ids), _BUNDLE_ID_CHUNK):
        chunk = ids[start : start + _BUNDLE_ID_CHUNK]
        stmt = select(SleepTopicBundle.id).where(
            SleepTopicBundle.id.in_(chunk), bundle_is_current()
        )
        current.update((await db.execute(stmt)).scalars().all())
    return current


def _item_date_row(memory: Memory) -> Any:
    """The fields ``utils.recall_order`` reads, from a memory row."""
    from types import SimpleNamespace

    from utils.event_dates import event_row_kwargs
    from utils.observed_at import observed_at_from_details

    return SimpleNamespace(
        memory_id=memory.id,
        created_at=memory.created_at,
        observed_at=observed_at_from_details(memory.details),
        **event_row_kwargs(memory.details),
    )


def render_bundle(
    bundle: SleepTopicBundle,
    members: Sequence[Memory],
    *,
    superseded_by: dict[UUID, UUID] | None = None,
    on_page: set[UUID] | None = None,
    max_chars: int = TOPIC_BUNDLE_MAX_CHARS,
) -> dict[str, Any]:
    """A bundle as a reply shows it (JSON-ready), from the live member rows.

    Items in date order (``utils.recall_order.date_sort_key``), each with its
    memory id, day, type and the first :data:`TOPIC_BUNDLE_SUMMARY_CHARS`
    characters of its current summary, plus ``superseded_by`` and
    ``on_page`` where they apply. Over ``max_chars`` characters (the JSON
    form) the oldest items are dropped first and ``truncated`` is true.
    ``total_items`` counts every member.
    """
    from utils.datetime import to_utc_iso
    from utils.recall_order import date_sort_key, row_date

    keyed = sorted(
        ((date_sort_key(_item_date_row(m)), m) for m in members), key=lambda pair: pair[0]
    )
    items: list[dict[str, Any]] = []
    for _, memory in keyed:
        day, _source = row_date(_item_date_row(memory))
        item: dict[str, Any] = {
            "memory_id": str(memory.id),
            "date": day,
            "type": memory.type,
            "summary": (memory.summary or "")[:TOPIC_BUNDLE_SUMMARY_CHARS],
        }
        newer = (superseded_by or {}).get(memory.id)
        if newer is not None:
            item["superseded_by"] = str(newer)
        if on_page and memory.id in on_page:
            item["on_page"] = True
        items.append(item)
    rendered: dict[str, Any] = {
        "bundle_id": str(bundle.id),
        "type": TOPIC_BUNDLE_TYPE,
        "derived": True,
        "form": "timeline",
        "built_at": to_utc_iso(bundle.built_at),
        "items": items,
        "total_items": len(items),
    }
    while len(rendered["items"]) > 1 and json_chars(rendered) > max_chars:
        rendered["items"] = rendered["items"][1:]
        rendered["truncated"] = True
    return rendered


async def _superseders(db: Any, member_ids: Sequence[UUID]) -> dict[UUID, UUID]:
    """Older memory -> its newest live superseder, for ``member_ids``."""
    if not member_ids:
        return {}
    newer = aliased(Memory)
    rows = (
        await db.execute(
            select(NeuralMemoryEdge.dst_id, NeuralMemoryEdge.src_id)
            .join(newer, newer.id == NeuralMemoryEdge.src_id)
            .where(
                NeuralMemoryEdge.dst_id.in_(list(member_ids)),
                NeuralMemoryEdge.edge_type == EDGE_TYPE_SUPERSEDES,
                newer.deleted_at.is_(None),
            )
            .order_by(newer.created_at, newer.id)
        )
    ).all()
    return dict(rows)


async def _members(
    db: Any, bundle_ids: Sequence[UUID], *, live_only: bool = False
) -> dict[UUID, list[Memory]]:
    """The member memory rows of ``bundle_ids`` (one statement).

    ``live_only`` (the listing, which shows bundles that are not current):
    only the members that are live, not suppressed by an erasure, in the
    bundle's context and written by the seed's author, and none at all while
    the seed itself is not. A recall reads a bundle only once
    :func:`current_bundle_ids` passed it, so it needs no filter.
    """
    if not bundle_ids:
        return {}
    stmt = (
        select(SleepTopicBundleMember.bundle_id, Memory)
        .join(Memory, Memory.id == SleepTopicBundleMember.memory_id)
        .where(SleepTopicBundleMember.bundle_id.in_(list(bundle_ids)))
    )
    if live_only:
        seed = aliased(Memory)
        stmt = (
            stmt.join(SleepTopicBundle, SleepTopicBundle.id == SleepTopicBundleMember.bundle_id)
            .join(seed, seed.id == SleepTopicBundle.seed_memory_id)
            .where(
                *(
                    clause
                    for row in (Memory, seed)
                    for clause in (
                        row.deleted_at.is_(None),
                        row.embedding_suppressed_at.is_(None),
                        row.context_id == SleepTopicBundle.context_id,
                    )
                ),
                Memory.user_id == seed.user_id,
            )
        )
    rows = (await db.execute(stmt)).all()
    grouped: dict[UUID, list[Memory]] = {}
    for bundle_id, memory in rows:
        grouped.setdefault(bundle_id, []).append(memory)
    return grouped


async def _superseded_members(
    db: Any, bundle_ids: Sequence[UUID], members: dict[UUID, list[Memory]]
) -> dict[UUID, UUID]:
    """``superseded_by`` for the members stored as superseded (read only then)."""
    flagged = (
        (
            await db.execute(
                select(SleepTopicBundleMember.memory_id).where(
                    SleepTopicBundleMember.bundle_id.in_(list(bundle_ids)),
                    SleepTopicBundleMember.was_superseded.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    known = {m.id for rows in members.values() for m in rows}
    return await _superseders(db, [m for m in flagged if m in known])


# ------------------------------------------------------------------ recall


def bundle_applies(
    request: RecallRequest,
    *,
    search_config: Any,
    context_ids: list[UUID] | None,
    selection: bool,
    response: RecallResponse,
) -> bool:
    """Whether a recall gets a bundle (the caller opted in).

    Read from what the recall already holds (no statement): the deployment
    switch, the context's ``sleep_topic_bundles`` (``timeline`` or ``qa``),
    the person's own credential, a single-context recall in relevance order
    with no selection plan and no filter (the REST route's ``context_id``
    aside), not degraded, with rows.

    A bundle shows summaries of up to 12 of its author's memories, rows the
    query did not match and superseded rows a recall hides among them, so it
    is for its author only: an agent-bound, delegated or connector
    credential gets none (``sleep_jobs_policy.own_credential``), as ``GET
    /contexts/{id}/topic-bundles`` refuses it. The callers opt in only for
    the person's own credential too (the REST route with
    ``own_credential()``, the MCP tool with ``get_mcp_notice_eligible()``).
    This check reads the three flags an API-key auth seam sets (agent-bound,
    delegated, connector), so it covers those keys for any caller that opts
    in; it does not recognise a share key, whose auth sets none of them. A
    share-key recall (``POST /api/v1/share/recall``) must never opt in: its
    principal is the key's creator, so this check would pass for it.
    """
    from services.sleep_jobs_policy import (
        SLEEP_TOPIC_BUNDLES,
        jobs_enabled,
        own_credential,
        stored_switch,
    )

    if not jobs_enabled() or search_config is None:
        return False
    if not own_credential():
        return False
    if stored_switch(search_config, SLEEP_TOPIC_BUNDLES) == "off":
        return False
    if context_ids or selection:
        return False
    if set(request.filters or {}) - _NEUTRAL_FILTER_KEYS:
        return False
    if request.order != "relevance":
        return False
    return not response.degraded and bool(response.results)


async def attach_topic_bundle(
    service: MemoryService,
    response: RecallResponse,
    *,
    user_id: str,
    context_id: UUID,
    workspace_id: UUID,
) -> RecallResponse:
    """``response`` with ``topic_bundles`` set, or unchanged.

    Commits the recall's session first (a no-op after the lane's commit), so
    one pooled connection is held at a time, then reads in a session of its
    own within :data:`TOPIC_BUNDLE_TIMEOUT_SECONDS`. Never raises: an error
    or a timeout is logged once (``topic_bundles_failed``) and the response
    goes back without the key. Writes nothing.
    """
    try:
        await service.db.commit()
        bundle = await asyncio.wait_for(
            _find(
                service,
                page=[item.memory_id for item in response.results],
                user_id=user_id,
                context_id=context_id,
                workspace_id=workspace_id,
            ),
            timeout=TOPIC_BUNDLE_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — a bundle never breaks a recall
        logger.warning(
            "topic_bundles_failed",
            context_id=str(context_id),
            error_class=type(exc).__name__,
        )
        return response
    if bundle is not None:
        from models.schemas import TopicBundle

        response.topic_bundles = [TopicBundle.model_validate(bundle)]
    return response


async def _find(
    service: MemoryService,
    *,
    page: list[UUID],
    user_id: str,
    context_id: UUID,
    workspace_id: UUID,
) -> dict[str, Any] | None:
    """The caller's bundle of the highest-ranked page row in one, if it may be served.

    Only bundles of this context whose seed the caller or a linked account
    wrote are looked at, so another member's bundle on a higher-ranked row
    of a shared context does not hide the caller's own.
    """
    from db.base import isolated_session

    async with isolated_session(service.db) as db:
        try:
            seed_row = aliased(Memory)
            rows = (
                await db.execute(
                    select(
                        SleepTopicBundleMember.memory_id,
                        SleepTopicBundleMember.bundle_id,
                        seed_row.user_id,
                    )
                    .join(SleepTopicBundle, SleepTopicBundle.id == SleepTopicBundleMember.bundle_id)
                    .join(seed_row, seed_row.id == SleepTopicBundle.seed_memory_id)
                    .where(
                        SleepTopicBundleMember.memory_id.in_(page),
                        SleepTopicBundle.context_id == context_id,
                    )
                )
            ).all()
            by_memory = {memory_id: (bundle_id, author) for memory_id, bundle_id, author in rows}
            own = await _own_authors(
                db,
                {author for _, author in by_memory.values()},
                user_id=user_id,
                workspace_id=workspace_id,
                context_id=context_id,
            )
            bundle_id = next(
                (by_memory[m][0] for m in page if m in by_memory and by_memory[m][1] in own),
                None,
            )
            if bundle_id is None:
                return None
            bundle = await db.get(SleepTopicBundle, bundle_id)
            if bundle is None:
                return None
            if bundle_id not in await current_bundle_ids(db, [bundle_id]):
                return None
            members = (await _members(db, [bundle_id])).get(bundle_id, [])
            from services.agent_binding_service import filter_memory_rows_by_binding

            _kept, denied = await filter_memory_rows_by_binding(
                db, list(members), operation=None, user_id=user_id
            )
            if denied:
                return None
            superseded = await _superseded_members(db, [bundle_id], {bundle_id: members})
            return render_bundle(bundle, members, superseded_by=superseded, on_page=set(page))
        finally:
            await db.rollback()


async def _own_authors(
    db: Any, authors: set[str], *, user_id: str, workspace_id: UUID, context_id: UUID
) -> set[str]:
    """The ``authors`` that are the caller or an account linked to it.

    Reads the linked accounts only when an author other than the caller is
    among them.
    """
    if authors <= {user_id}:
        return set(authors)
    from services.search_service import own_author_ids

    linked = await own_author_ids(db, user_id, workspace_id=workspace_id, context_ids=[context_id])
    return {author for author in authors if author == user_id or author in linked}


# --------------------------------------------------------------- listing


async def list_bundles(
    db: Any,
    *,
    authors: Sequence[str],
    context_id: UUID,
    limit: int,
    after: UUID | None = None,
) -> tuple[list[dict[str, Any]], UUID | None]:
    """The bundles of ``authors`` in a context, rendered, by id; and the next cursor.

    Each carries ``current`` (whether a recall may serve it now),
    ``similarity_threshold`` and ``report_id`` besides the rendered items.
    Every member still live there is listed, with no character cap (the
    recall's 2,000 characters do not apply), so the page names each source
    id; a member forgotten, suppressed by an erasure, moved out or written by
    someone else since is not, and ``total_items`` counts what is listed.
    """
    stmt = (
        select(SleepTopicBundle)
        .where(SleepTopicBundle.context_id == context_id, bundle_author_clause(authors))
        .order_by(SleepTopicBundle.id)
        .limit(limit + 1)
    )
    if after is not None:
        stmt = stmt.where(SleepTopicBundle.id > after)
    bundles = list((await db.execute(stmt)).scalars().all())
    more = len(bundles) > limit
    bundles = bundles[:limit]
    ids = [b.id for b in bundles]
    current = await current_bundle_ids(db, ids)
    members = await _members(db, ids, live_only=True)
    superseded = await _superseded_members(db, ids, members)
    page = []
    for bundle in bundles:
        rendered = render_bundle(
            bundle, members.get(bundle.id, []), superseded_by=superseded, max_chars=sys.maxsize
        )
        page.append(
            {
                **rendered,
                "current": bundle.id in current,
                "similarity_threshold": bundle.similarity_threshold,
                "report_id": str(bundle.report_id) if bundle.report_id else None,
                "member_count": bundle.member_count,
            }
        )
    return page, (bundles[-1].id if more and bundles else None)


async def bundle_stats(db: Any, *, authors: Sequence[str], context_id: UUID) -> dict[str, int]:
    """``{topic_bundles, topic_bundles_stale}`` for ``authors`` in a context.

    One statement that counts by predicate (no id list), however many
    bundles the authors have.
    """
    total, current = (
        await db.execute(
            select(func.count(), func.count().filter(bundle_is_current())).where(
                SleepTopicBundle.context_id == context_id, bundle_author_clause(authors)
            )
        )
    ).one()
    return {"topic_bundles": int(total), "topic_bundles_stale": int(total) - int(current)}


# ---------------------------------------------------------------- erasure


async def erase_subject_bundles(db: Any, user_id: str) -> dict[str, int]:
    """Delete the bundles whose seed ``user_id`` wrote and the phase's actions.

    The bundles are found through their seed memory's author, so this runs
    before an erasure replaces the surviving rows' ``user_id``. The
    ``topic_bundle`` actions under the subject's Sleep reports go too: they
    name the subject's memories. Returns the counts.
    """
    from typing import cast

    from sqlalchemy.engine import CursorResult

    bundles = cast(
        CursorResult[Any],
        await db.execute(
            delete(SleepTopicBundle)
            .where(bundle_author_clause([user_id]))
            .execution_options(synchronize_session=False)
        ),
    )
    actions = cast(
        CursorResult[Any],
        await db.execute(
            delete(SleepAction)
            .where(
                SleepAction.phase == TOPIC_BUNDLE_PHASE,
                SleepAction.report_id.in_(
                    select(SleepReport.id).where(SleepReport.user_id == user_id)
                ),
            )
            .execution_options(synchronize_session=False)
        ),
    )
    return {
        "sleep_topic_bundles": bundles.rowcount or 0,
        "sleep_topic_bundle_actions": actions.rowcount or 0,
    }


def built_at_now() -> datetime:
    """The ``built_at`` of a bundle a run writes now (naive UTC)."""
    from utils.datetime import utcnow

    return utcnow()
