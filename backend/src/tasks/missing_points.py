"""Find embedded memories whose vector point is missing and queue them again (#3317).

``python -m src.cli.requeue_missing_points`` runs it. A row whose
``embedding_status`` is ``success`` says its point is in the vector store. When
the point is not there (a store restored from an older backup, a write lost
after the row was marked), recall never returns the memory and the embedding
sweep passes it over. This pass compares the two and, in apply mode, puts such
rows back to ``pending``: the sweep claims them and writes the whole point
again (dense and keyword vector, payload) and the content chunks.

Which rows. The live, embedded rows of a context as the other passes take them
(``tasks.keyword_rebuild``): not forgotten, not suppressed by an erasure; a
superseded row is live and keeps its point. ``pending``, ``processing`` and
``failed`` rows are counted (``not_embedded``) and never changed.

Which point. The one the embedding pipeline writes for the row:

* a row that owns a resource point: that point, when its context holds the
  resource's slug. When the context released the slug, or another context's
  document is in the point, the row is not supposed to own it: it is left to
  ``repair_resource_point_holders`` and counted (``resource_rows_left``). So
  is every such row with the LanceDB store, which holds no resource points.
* every other row: the point it names or the one under its own id (the
  pipeline writes the latter).

A point whose payload names another context does not count as the row's: recall
filters on it.

Writers that run at the same time. A page is read first (rows, then points)
without a lock. A row found without a point is then confirmed: it must still be
the same live, embedded row, with the same point id, claim stamp and edit time
as when it was listed. An embedding run, an edit, a forget or an index of a
newer version changes one of them, and the row is counted ``changed`` and left.
Apply confirms in the transaction that re-queues: it holds the point-writer
lock (which keeps out an embedding switch and an erasure's vector step), locks
the rows ``FOR NO KEY UPDATE SKIP LOCKED`` and looks the points up once more
under those locks. The pipeline writes a point before it marks the row, so a
row that is ``success`` under the lock had its point written before the lookup.

Contexts left alone, counted and named:

* ``erasure``: an erasure is scheduled or running for the author of a live
  memory, the context's creator or the workspace's owner, or its vector
  cleanup is not finished. The vector step runs before the database step, so
  missing points are expected there.
* ``migrating``: another memory collection holds points of the context: an
  embedding migration that has not switched yet, or one whose source was not
  purged. ``include_migrating`` takes them as well (the points are looked up in
  the collection the context routes to). A context whose routing changes during
  the run is always left.
* ``managed``: feed-managed (``sync_managed_guard``), as every other pass.

A store that is not the deployment's own (wrong settings) looks like one that
lost every point. ``store_refusal`` tells from a plan that the store does not
look like the right one; the caller must not start the write pass then unless
the operator says the store was lost.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from db.point_writer_lock import hold_point_writer_lock
from db.qdrant import (
    _active_store,
    collection_has_context_points,
    ensure_kagura_memories_collection,
    list_memory_collections,
    retrieve_point_contexts,
)
from models.auth import Context, Workspace
from models.erasure import STATUS_COOLING_OFF, STATUS_IN_PROGRESS, ErasureRequest
from models.memory import Memory
from models.vector_erasure import VectorErasureJob
from services.context_routing import resolve_collection_name, resolve_context_embedding
from services.resource_indexer import names_own_resource_point
from tasks.keyword_rebuild import _contexts, _live, _managed_state
from utils.exceptions import NotFoundException
from utils.logger import get_logger

logger = get_logger(__name__)

#: Rows per page (one point lookup, at most one lock window).
PAGE_SIZE = 200
#: A run that finds no point at all is taken for one against the wrong store
#: above this many missing rows. A small context can lose all it has.
MAX_MISSING_WITHOUT_ANY_POINT = 20

Progress = Callable[[str], None]
LeftReason = Literal["managed", "erasure", "migrating"]
Verdict = Literal["present", "missing", "resource"]

#: The erasure states in which the subject's points may already be gone: a
#: vector step that failed part-way puts the request back to ``cooling_off``.
_ERASURE_STATUSES = (STATUS_COOLING_OFF, STATUS_IN_PROGRESS)


@dataclass
class ContextReport:
    """One context with something to report."""

    context_id: UUID
    rows: int = 0
    missing: int = 0
    #: The rows found (plan) or re-queued (apply), when the caller asked for them.
    missing_ids: list[UUID] = field(default_factory=list)
    #: The collection the context routes to, when it does not exist.
    absent_collection: str | None = None
    left: LeftReason | None = None


@dataclass
class MissingPoints:
    """What a run found (plan) or re-queued (apply)."""

    dry_run: bool
    contexts: int = 0
    #: Live embedded rows compared with the store.
    rows: int = 0
    #: Rows whose point is missing; in apply mode these were re-queued.
    missing: int = 0
    #: Points the store holds under the ids looked up, whatever context they name.
    points_found: int = 0
    #: Rows without a point when listed that changed, were locked by another
    #: writer or got their point before they were confirmed.
    changed: int = 0
    not_embedded: int = 0
    resource_rows_left: int = 0
    managed_contexts: int = 0
    erasure_contexts: int = 0
    migrating_contexts: int = 0
    reports: list[ContextReport] = field(default_factory=list)
    #: The last context finished: ``--after`` of the next run.
    last_context: UUID | None = None
    #: ``"limit"`` when ``--limit`` contexts were done and more remain.
    stopped: str | None = None
    seconds: float = 0.0


class VectorStoreAbsent(Exception):
    """The write pass met a collection that does not exist, and may not assume it was lost."""

    def __init__(self, collection: str) -> None:
        super().__init__(
            f"the collection {collection} does not exist in the vector store: {_CHECK_STORE}"
        )


_CHECK_STORE = (
    "check that the vector store settings are the API's own (KAGURA_VECTOR_BACKEND, and QDRANT_URL or "
    "KAGURA_LANCE_DB_PATH, which is relative to the working directory by default). If the store "
    "was really lost, pass --store-was-lost"
)


def store_refusal(plan: MissingPoints) -> str | None:
    """Why ``plan`` must not be applied: its store does not look like the right one.

    A collection that does not exist, or no point under any id looked up in the
    whole run while more than ``MAX_MISSING_WITHOUT_ANY_POINT`` rows miss theirs.
    """
    absent = sorted({r.absent_collection for r in plan.reports if r.absent_collection})
    if absent:
        names = ", ".join(absent)
        return f"no such collection in the vector store: {names}; {_CHECK_STORE}"
    if plan.points_found == 0 and plan.missing > MAX_MISSING_WITHOUT_ANY_POINT:
        return (
            f"the vector store holds no point of any row compared, {plan.missing} are missing; "
            f"{_CHECK_STORE}"
        )
    return None


class _ContextLeft(Exception):
    """The context takes no re-queue now."""

    def __init__(self, reason: LeftReason) -> None:
        super().__init__(reason)
        self.reason: LeftReason = reason


@dataclass(frozen=True)
class _Row:
    """The columns that address a row's point and tell whether the row moved."""

    id: UUID
    summary_embedding_id: UUID | None
    resource_id: str | None
    resource_doc_id: str | None
    resource_version: int | None
    updated_at: datetime | None
    embedding_attempted_at: datetime | None

    @property
    def owns_resource_point(self) -> bool:
        return names_own_resource_point(
            self.summary_embedding_id,
            self.resource_id,
            self.resource_doc_id,
            self.resource_version,
        )

    @property
    def point_ids(self) -> tuple[str, ...]:
        """The points that can be this row's (see the module docstring)."""
        named = self.summary_embedding_id or self.id
        if self.owns_resource_point or named == self.id:
            return (str(named),)
        return (str(named), str(self.id))


_ROW_COLUMNS = (
    Memory.id,
    Memory.summary_embedding_id,
    Memory.resource_id,
    Memory.resource_doc_id,
    Memory.resource_version,
    Memory.updated_at,
    Memory.embedding_attempted_at,
)


def _verdict(
    row: _Row, points: dict[str, str | None], context_id: UUID, slug: str | None, *, lance: bool
) -> Verdict:
    """Whether ``row``'s point is in ``points`` (``{point id: its context_id}``)."""
    context = str(context_id)
    if row.owns_resource_point:
        (point_id,) = row.point_ids
        if lance or row.resource_id != slug:
            return "resource"
        if point_id not in points:
            return "missing"
        return "present" if points[point_id] == context else "resource"
    held = any(points.get(point_id) == context for point_id in row.point_ids)
    return "present" if held else "missing"


async def _lookup(collection: str, rows: Sequence[_Row]) -> dict[str, str | None] | None:
    ids = sorted({point_id for row in rows for point_id in row.point_ids})
    return await retrieve_point_contexts(collection, ids)


async def _slug(db: AsyncSession, context_id: UUID) -> str | None:
    """The resource slug the live context holds."""
    return await db.scalar(
        select(Context.resource_id).where(Context.id == context_id, Context.deleted_at.is_(None))
    )


async def _under_erasure(db: AsyncSession, context_id: UUID) -> bool:
    """Whether an erasure may have taken, or is about to take, points of the context."""
    live_row = (Memory.context_id == context_id, Memory.deleted_at.is_(None))
    subject = ErasureRequest.user_id
    running = exists().where(
        ErasureRequest.status.in_(_ERASURE_STATUSES),
        or_(
            exists().where(*live_row, Memory.user_id == subject),
            exists().where(
                Context.id == context_id,
                Workspace.id == Context.workspace_id,
                or_(Context.created_by == subject, Workspace.owner_user_id == subject),
            ),
        ),
    )
    cleaning = exists().where(
        VectorErasureJob.completed_at.is_(None), VectorErasureJob.memory_id == Memory.id, *live_row
    )
    return bool(await db.scalar(select(or_(running, cleaning))))


async def _under_migration(context_id: UUID, collection: str) -> bool:
    """Whether a collection the context does not route to holds points of it."""
    for name in await list_memory_collections():
        if name != collection and await collection_has_context_points(name, str(context_id)):
            return True
    return False


async def _check_context(db: AsyncSession, context_id: UUID) -> None:
    """Raise when the context is feed-managed or under an erasure."""
    if await _managed_state(db, context_id) is not None:
        raise _ContextLeft("managed")
    if await _under_erasure(db, context_id):
        raise _ContextLeft("erasure")


async def _list_page(
    db: AsyncSession, context_id: UUID, after_id: UUID | None, page_size: int
) -> tuple[list[_Row], int, UUID | None]:
    """The next page's embedded rows, how many are not embedded, and its last id."""
    stmt = select(Memory.embedding_status, *_ROW_COLUMNS).where(*_live(context_id))
    if after_id is not None:
        stmt = stmt.where(Memory.id > after_id)
    listed = (await db.execute(stmt.order_by(Memory.id).limit(page_size))).all()
    rows = [_Row(*row[1:]) for row in listed if row[0] == "success"]
    return rows, len(listed) - len(rows), listed[-1][1] if listed else None


async def _confirm(
    db: AsyncSession,
    context_id: UUID,
    collection: str,
    found: Sequence[_Row],
    *,
    dry_run: bool,
    lance: bool,
    store_was_lost: bool,
) -> list[UUID]:
    """The rows of ``found`` that are still missing their point; re-queued in apply mode.

    One transaction. The order is the point-writer lock, then the rows
    (``SKIP LOCKED``: this never waits on a row while it holds that lock).

    Raises:
        _ContextLeft: The context became managed, came under an erasure or
            changed its routing since the page was read.
        VectorStoreAbsent: The collection is gone, without ``store_was_lost``.
    """
    if not dry_run:
        await hold_point_writer_lock(db)
    await _check_context(db, context_id)
    if await resolve_collection_name(db, context_id) != collection:
        raise _ContextLeft("migrating")
    stmt = (
        select(*_ROW_COLUMNS)
        .where(
            Memory.id.in_([row.id for row in found]),
            *_live(context_id),
            Memory.embedding_status == "success",
        )
        .order_by(Memory.id)
    )
    if not dry_run:
        stmt = stmt.with_for_update(skip_locked=True, key_share=True)
    listed = {row.id: row for row in found}
    same = [
        row
        for row in (_Row(*values) for values in (await db.execute(stmt)).all())
        if listed[row.id] == row
    ]
    if dry_run or not same:
        return [row.id for row in same]

    slug = await _slug(db, context_id)
    points = await _lookup(collection, same)
    if points is None:
        if not store_was_lost:
            raise VectorStoreAbsent(collection)
        points = {}
    missing = [
        row.id for row in same if _verdict(row, points, context_id, slug, lance=lance) == "missing"
    ]
    if missing:
        # The state the sweep and the claim take (``process_pending_embedding``),
        # with a fresh retry budget, as an embedding switch re-queues. Not
        # ``embedding_attempted_at`` (the claim's own stamp) nor ``updated_at``
        # (an edit's cue).
        await db.execute(
            update(Memory)
            .where(Memory.id.in_(missing))
            .values(embedding_status="pending", embedding_error=None, embedding_retry_count=0)
            .execution_options(synchronize_session=False)
        )
    return missing


async def _scan_context(
    db: AsyncSession,
    context_id: UUID,
    result: MissingPoints,
    report: ContextReport,
    *,
    page_size: int,
    lance: bool,
    include_migrating: bool,
    store_was_lost: bool,
    with_ids: bool,
    progress: Progress | None,
) -> None:
    await _check_context(db, context_id)
    collection = await resolve_collection_name(db, context_id)
    _, dimensions = await resolve_context_embedding(db, context_id)
    slug = await _slug(db, context_id)
    # Every store read below runs outside a transaction (the pages' are short).
    await db.rollback()
    if not include_migrating and await _under_migration(context_id, collection):
        raise _ContextLeft("migrating")

    after_id: UUID | None = None
    while True:
        rows, not_embedded, last_id = await _list_page(db, context_id, after_id, page_size)
        await db.rollback()
        if last_id is None:
            return
        after_id = last_id
        result.not_embedded += not_embedded
        result.rows += len(rows)
        report.rows += len(rows)
        points = await _lookup(collection, rows)
        if points is None:
            points = {}
            report.absent_collection = collection
        result.points_found += len(points)
        verdicts = {row.id: _verdict(row, points, context_id, slug, lance=lance) for row in rows}
        result.resource_rows_left += sum(v == "resource" for v in verdicts.values())
        found = [row for row in rows if verdicts[row.id] == "missing"]
        if found:
            if report.absent_collection is not None and not result.dry_run:
                if not store_was_lost:
                    raise VectorStoreAbsent(collection)
                # The pipeline writes a summary point into an existing Qdrant
                # collection only; on LanceDB its first write creates the table.
                # Idempotent, so once per page is fine.
                if not lance:
                    await ensure_kagura_memories_collection(dimensions, collection)
            missing = await _confirm(
                db,
                context_id,
                collection,
                found,
                dry_run=result.dry_run,
                lance=lance,
                store_was_lost=store_was_lost,
            )
            if result.dry_run:
                await db.rollback()
            else:
                await db.commit()
            result.changed += len(found) - len(missing)
            result.missing += len(missing)
            report.missing += len(missing)
            if with_ids:
                report.missing_ids.extend(missing)
            if missing and not result.dry_run:
                logger.info(
                    "missing_points_requeued",
                    context_id=str(context_id),
                    collection=collection,
                    rows=len(missing),
                )
        if progress is not None:
            progress(f"context {context_id}: {report.rows} rows, {report.missing} without a point")


async def run_missing_points(
    db: AsyncSession,
    *,
    context_id: UUID | None = None,
    after: UUID | None = None,
    limit: int | None = None,
    dry_run: bool = True,
    include_migrating: bool = False,
    store_was_lost: bool = False,
    with_ids: bool = False,
    page_size: int = PAGE_SIZE,
    progress: Progress | None = None,
) -> MissingPoints:
    """Find, and in apply mode re-queue, the embedded rows without a point.

    Args:
        db: A session; the run ends its transaction after every page.
        context_id: One live context; ``None`` = every live context, by id.
        after: Every context: only those with an id above this (``resume``).
        limit: Every context: at most this many contexts in this run.
        dry_run: Report only (no lock on a row, no write).
        include_migrating: Also take contexts another collection holds points of.
        store_was_lost: Apply: a collection that does not exist was lost, so
            create it (Qdrant) and re-queue its rows. Without it the run stops
            there. Whether to apply at all is ``store_refusal`` on the plan.
        with_ids: Keep the row ids in the reports.
        page_size: Rows per page.
        progress: Called with a line after each page.

    Returns:
        The counts, and a report per context that has missing rows or was left.

    Raises:
        NotFoundException: ``context_id`` names no live context.
        VectorStoreAbsent: Apply without ``store_was_lost`` met a collection
            that does not exist (dropped after the plan was checked).
        QdrantError: The vector store could not be read. What was re-queued
            before stays; a rerun goes on from there.
    """
    started = time.monotonic()
    result = MissingPoints(dry_run=dry_run)
    lance = _active_store() is not None
    if context_id is not None and not await db.scalar(
        select(Context.id).where(Context.id == context_id, Context.deleted_at.is_(None))
    ):
        raise NotFoundException("Context", str(context_id))
    contexts, more = await _contexts(db, context_id, after, limit)
    await db.rollback()
    for current in contexts:
        report = ContextReport(current)
        try:
            await _scan_context(
                db,
                current,
                result,
                report,
                page_size=page_size,
                lance=lance,
                include_migrating=include_migrating,
                store_was_lost=store_was_lost,
                with_ids=with_ids,
                progress=progress,
            )
        except _ContextLeft as left:
            await db.rollback()
            report.left = left.reason
            counter = f"{left.reason}_contexts"
            setattr(result, counter, getattr(result, counter) + 1)
        if report.missing or report.left:
            result.reports.append(report)
        result.contexts += 1
        result.last_context = current
    if more:
        result.stopped = "limit"
    result.seconds = time.monotonic() - started
    return result
