"""Memory repository for data access operations."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, NamedTuple, cast
from uuid import UUID

from sqlalchemy import TextClause, and_, bindparam, desc, func, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.elements import ColumnElement

from models.auth import CONTEXT_TRUST_TIER_TRUSTED, Context
from models.memory import (
    SOURCE_TYPE_CONNECTOR,
    Memory,
    pinned_predicate,
    resource_owned_predicate,
    tool_triggered_predicate,
)
from repositories.base import BaseRepository
from utils.datetime import utcnow
from utils.exceptions import NotFoundException
from utils.logger import get_logger

logger = get_logger(__name__)


# Issue #1985: every multi-row write to ``memories`` from a read path takes its
# row locks in ``id`` order through an ordered ``FOR UPDATE`` subquery. A plain
# ``UPDATE ... WHERE id = ANY(:ids)`` locks rows in whatever order the plan
# visits them, so two concurrent recalls over overlapping pages could still
# lock the same rows in opposite orders and deadlock (SQLSTATE 40P01).
#
# The access-stat statements add ``SKIP LOCKED``: statistics are best-effort,
# so a row another transaction holds (a concurrent recall, or a Sleep run that
# keeps its transaction open across passes) is simply not bumped this time. A
# statement that never waits cannot be part of a deadlock cycle. The cost is
# that ``access_count`` / ``last_used_at`` / ``accessed_by_clients`` can miss a
# surfacing under contention.
_IDS_PARAM = bindparam("ids", type_=PG_ARRAY(PG_UUID(as_uuid=True)))


# The client append is a CASE, not a WHERE filter (#457): a row the client
# already touched still has its access_count bumped. The statements are built
# once from literal fragments; every value is a bound parameter (``ids``,
# ``client``, ``now``, ``delivered``).
_DELIVERED_PARAM = bindparam("delivered", type_=PG_ARRAY(PG_UUID(as_uuid=True)))
_ACCESS_STATS_HEAD = "UPDATE memories AS m SET access_count = m.access_count + 1, "
_ADOPTION_SET = "reference_count = m.reference_count + 1, "
# #3022: the delivery stamp rides on the same statement (no extra round trip).
# A surfacing write stamps only the rows in ``:delivered`` (the recall rows that
# carried content); an adoption write (reference(), its first continuation)
# ships content, so it stamps every row it bumps.
_DELIVERY_SURFACING_SET = (
    "last_delivered_at = CASE WHEN m.id = ANY(:delivered) THEN :now "
    "ELSE m.last_delivered_at END, "
    "first_delivered_at = CASE WHEN m.id = ANY(:delivered) "
    "THEN COALESCE(m.first_delivered_at, :now) ELSE m.first_delivered_at END, "
)
_DELIVERY_ADOPTION_SET = (
    "last_delivered_at = :now, first_delivered_at = COALESCE(m.first_delivered_at, :now), "
)
_ACCESS_STATS_TAIL = (
    "last_used_at = :now, "
    "accessed_by_clients = CASE "
    "WHEN CAST(:client AS VARCHAR) = ANY(COALESCE(m.accessed_by_clients, CAST('{}' AS VARCHAR[]))) "
    "THEN m.accessed_by_clients "
    "ELSE array_append(COALESCE(m.accessed_by_clients, CAST('{}' AS VARCHAR[])), "
    "CAST(:client AS VARCHAR)) END "
    "FROM (SELECT id FROM memories WHERE id = ANY(:ids) AND deleted_at IS NULL "
    "ORDER BY id FOR UPDATE SKIP LOCKED) AS locked "
    "WHERE m.id = locked.id "
    "RETURNING m.id, m.access_count, m.reference_count, m.last_used_at, "
    "m.accessed_by_clients, m.scope, m.first_delivered_at, m.last_delivered_at"
)

# Surfacing access (recall, explore): access_count only; the delivery stamp
# only for ``:delivered``.
ACCESS_STATS_STATEMENT: TextClause = text(
    _ACCESS_STATS_HEAD + _DELIVERY_SURFACING_SET + _ACCESS_STATS_TAIL
).bindparams(_IDS_PARAM, _DELIVERED_PARAM)
# Adoption access (reference(), #1046): access_count and reference_count, and
# the delivery stamp for every row.
ADOPTION_ACCESS_STATS_STATEMENT: TextClause = text(
    _ACCESS_STATS_HEAD + _ADOPTION_SET + _DELIVERY_ADOPTION_SET + _ACCESS_STATS_TAIL
).bindparams(_IDS_PARAM)

# #3022: the delivery stamp alone, for the user facts lane (its rows bump no
# access counter) and the MCP recall tool's fitted reply (its access write
# already ran). Lock-ordered and never waiting, like the statements above.
DELIVERY_STAMP_STATEMENT: TextClause = text(
    "UPDATE memories AS m SET last_delivered_at = :now, "
    "first_delivered_at = COALESCE(m.first_delivered_at, :now) "
    "FROM (SELECT id FROM memories WHERE id = ANY(:ids) AND deleted_at IS NULL "
    "ORDER BY id FOR UPDATE SKIP LOCKED) AS locked "
    "WHERE m.id = locked.id RETURNING m.id"
).bindparams(_IDS_PARAM)

# Working → persistent promotion (bound ``ids``, ``now``). Sleep and the
# legacy consolidation task are the authority and wait for their rows
# (PROMOTE_STATEMENT); recall's opportunistic promotion never waits and leaves
# a held row for a later recall or the next Sleep run (PROMOTE_SKIP_LOCKED).
_PROMOTE_HEAD = (
    "UPDATE memories AS m SET scope = 'persistent', promoted_at = :now "
    "FROM (SELECT id FROM memories WHERE id = ANY(:ids) AND deleted_at IS NULL "
    "AND scope <> 'persistent' ORDER BY id FOR UPDATE"
)
_PROMOTE_TAIL = ") AS locked WHERE m.id = locked.id RETURNING m.id, m.promoted_at"
PROMOTE_STATEMENT: TextClause = text(_PROMOTE_HEAD + _PROMOTE_TAIL).bindparams(_IDS_PARAM)
PROMOTE_SKIP_LOCKED_STATEMENT: TextClause = text(
    _PROMOTE_HEAD + " SKIP LOCKED" + _PROMOTE_TAIL
).bindparams(_IDS_PARAM)


class AccessStats(NamedTuple):
    """A memory's statistics as the access-stat statement left them (#1985).

    Read from the locked, updated row, so a caller deciding promotion sees
    every client and count, including a concurrent recall's.
    """

    access_count: int
    reference_count: int
    last_used_at: datetime | None
    accessed_by_clients: list[str] | None
    scope: str
    # #3022: the delivery stamps as the statement left them.
    first_delivered_at: datetime | None = None
    last_delivered_at: datetime | None = None


def _loaded_memory(db: AsyncSession, memory_id: UUID) -> Memory | None:
    """The ``Memory`` already in ``db``'s identity map for ``memory_id``, if any.

    A set-based UPDATE bypasses the ORM, so the caller copies the returned
    values onto this object with ``set_committed_value`` (current, not dirty).
    Mock sessions have no real identity map and yield None.
    """
    sync_session = getattr(db, "sync_session", None)
    if not isinstance(sync_session, Session):
        return None
    obj = sync_session.identity_map.get(sync_session.identity_key(Memory, memory_id))
    return obj if isinstance(obj, Memory) else None


class MemoryRepository(BaseRepository[Memory]):
    """Memory repository for PostgreSQL operations."""

    def __init__(self, db: AsyncSession):
        """Initialize repository.

        Args:
            db: Database session
        """
        self.db = db

    async def get(
        self, id: UUID, *, include_deleted: bool = False, for_update: bool = False
    ) -> Memory | None:
        """Get memory by ID.

        #1316/#1320: soft-deleted (tombstoned) rows are EXCLUDED by default —
        every read/mutation path that fetches by id must treat a forgotten
        memory as absent during the retention window. The only caller that
        legitimately needs tombstones is ``patch_memory`` (its #439 contract
        returns 410 ``MemoryGoneError`` to authorized callers); it opts in
        with ``include_deleted=True``.

        Args:
            id: Memory UUID
            include_deleted: When True, return the row even if soft-deleted.
            for_update: #2043 — lock the row (``SELECT ... FOR NO KEY
                UPDATE``) until the transaction ends, and overwrite an
                already-loaded instance with the locked state
                (``populate_existing``). The edit paths re-read their target
                this way after authorization, so the version check and the
                version bump see the latest commit. ``NO KEY``: an edit never
                changes the id, and ``FOR UPDATE`` would also wait on every
                foreign key check holding the row ``KEY SHARE`` (a Sleep run's
                uncommitted ledger or edge row, until the run commits; #3245).

        Returns:
            Memory or None
        """
        stmt = select(Memory).where(Memory.id == id)
        if not include_deleted:
            stmt = stmt.where(Memory.deleted_at.is_(None))
        if for_update:
            stmt = stmt.with_for_update(key_share=True).execution_options(populate_existing=True)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def list(
        self, skip: int = 0, limit: int = 100, filters: dict | None = None
    ) -> list[Memory]:
        """List memories with filters.

        Args:
            skip: Offset
            limit: Max results
            filters: Optional filters (user_id, scope, type, etc.)

        Returns:
            List of memories
        """
        query = select(Memory)

        # Apply filters
        if filters:
            conditions = []

            if "user_id" in filters:
                conditions.append(Memory.user_id == filters["user_id"])

            if "scope" in filters:
                conditions.append(Memory.scope == filters["scope"])

            if "type" in filters:
                conditions.append(Memory.type == filters["type"])

            if conditions:
                query = query.where(and_(*conditions))

        # Order by created_at DESC, with id as a unique tiebreaker so
        # pagination is deterministic when rows share a created_at value
        # (a tie on created_at otherwise lets Postgres return an arbitrary,
        # unstable order across the offset/limit windows, which can skip or
        # duplicate rows between pages). Mirrors the tiebreaker pattern used
        # by the importance-ordered query below.
        query = query.order_by(desc(Memory.created_at), desc(Memory.id))

        # Pagination
        query = query.offset(skip).limit(limit)

        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def list_working_with_resource_owned(
        self, user_id: str, limit: int = 100
    ) -> list[tuple[Memory, bool]]:
        """A user's working memories, each with whether the resource indexer owns it.

        The rows ``list(filters={"user_id": ..., "scope": "working"})`` returns
        (newest first, ``limit`` of them), read in one statement together with
        ``resource_owned_predicate()`` (#2996): the legacy consolidation pass
        decides on that flag, the one rule every automated pass applies.
        """
        query = (
            select(Memory, resource_owned_predicate().label("resource_owned"))
            .where(Memory.user_id == user_id, Memory.scope == "working")
            .order_by(desc(Memory.created_at), desc(Memory.id))
            .limit(limit)
        )
        result = await self.db.execute(query)
        return [(memory, bool(owned)) for memory, owned in result.tuples().all()]

    async def create(self, memory: Memory) -> Memory:
        """Create new memory.

        Args:
            memory: Memory entity

        Returns:
            Created memory
        """
        from services.sync_managed_guard import assert_memory_mutable

        await assert_memory_mutable(self.db, memory)
        self.db.add(memory)
        await self.db.flush()
        await self.db.refresh(memory)

        logger.info("memory_created", memory_id=str(memory.id), user_id=memory.user_id)

        return memory

    async def update(self, id: UUID, memory: Memory, *, touch: bool = True) -> Memory:
        """Update memory.

        Args:
            id: Memory ID
            memory: Updated memory data
            touch: Stamp ``updated_at``. ``forget`` passes ``False``: a soft
                delete is dated by ``deleted_at``, and ``updated_at`` means
                "a person changed this" to ``list`` / ``changes_since`` (#1924)

        Returns:
            Updated memory

        Raises:
            NotFoundException: If memory not found
        """
        # include_deleted=True: callers gate tombstone visibility at the
        # service layer; the internal fetch must still see the row that the
        # caller already holds. Critically, forget() stamps deleted_at on the
        # in-session object BEFORE calling update() — the SELECT here
        # autoflushes that change, and a default-filtered fetch would then
        # miss its own row and break soft-delete (#1316 refactor).
        from services.sync_managed_guard import assert_memory_mutable

        await assert_memory_mutable(self.db, memory)
        existing = await self.get(id, include_deleted=True)
        if not existing:
            raise NotFoundException("Memory", str(id))

        # Update fields
        for key, value in memory.__dict__.items():
            if not key.startswith("_") and key != "id":
                setattr(existing, key, value)

        if touch:
            existing.updated_at = utcnow()
        await self.db.flush()
        await self.db.refresh(existing)

        logger.info("memory_updated", memory_id=str(id))

        return existing

    async def delete(self, id: UUID) -> bool:
        """Delete memory.

        Args:
            id: Memory ID

        Returns:
            True if deleted
        """
        # include_deleted=True: hard-delete is how the nightly retention purge
        # (tasks/neural_tasks.cleanup_deleted_memories_task) erases tombstoned
        # rows after the retention window — a default-filtered fetch would
        # make the purge a silent no-op and retention/erasure would never
        # physically happen (#1316 review sweep).
        with self.db.no_autoflush:
            memory = await self.get(id, include_deleted=True)
        if not memory:
            return False

        # Physical retention/erasure of an existing tombstone remains possible.
        if memory.deleted_at is None:
            from services.sync_managed_guard import assert_memory_mutable

            await assert_memory_mutable(self.db, memory)

        await self.db.delete(memory)
        await self.db.flush()

        logger.info("memory_deleted", memory_id=str(id))

        return True

    async def soft_delete(
        self,
        memory_id: UUID,
        *,
        deleted_by: str,
        only_if: ColumnElement[bool] | None = None,
    ) -> int:
        """Tombstone a memory (``deleted_at`` + ``deleted_by``) without deleting the row.

        #1520: consolidation's archive branch wrote this (until #3021, which
        removed archiving), so an archive landed in the same restorable lane as
        a merge loser instead of being a hard ``DELETE`` that
        ``rollback_sleep_run`` cannot undo.

        ``only_if`` (#1523) is an extra WHERE predicate evaluated at stamp time,
        so a caller whose candidate fetch was not locked can refuse a row whose
        state changed in between (e.g. ``not_pinned_predicate()``): the refusal
        is the UPDATE's own predicate, not a read-then-write.

        Returns:
            Rows stamped: 1, or 0 when the row is missing, already tombstoned
            (idempotent — a second stamp must not move ``deleted_at`` and
            shorten the retention window), or excluded by ``only_if``.
        """
        from services.sync_managed_guard import assert_memory_mutable

        with self.db.no_autoflush:
            memory = await self.get(memory_id, include_deleted=True)
        if memory is not None:
            await assert_memory_mutable(self.db, memory)
        stmt = update(Memory).where(Memory.id == memory_id, Memory.deleted_at.is_(None))
        if only_if is not None:
            stmt = stmt.where(only_if)
        result = await self.db.execute(stmt.values(deleted_at=utcnow(), deleted_by=deleted_by))
        return cast(CursorResult[Any], result).rowcount

    async def count(self, filters: dict | None = None) -> int:
        """Count memories.

        Args:
            filters: Optional filters

        Returns:
            Memory count
        """
        query = select(func.count(Memory.id))

        if filters:
            conditions = []

            if "user_id" in filters:
                conditions.append(Memory.user_id == filters["user_id"])

            if "scope" in filters:
                conditions.append(Memory.scope == filters["scope"])

            if conditions:
                query = query.where(and_(*conditions))

        result = await self.db.execute(query)
        return result.scalar_one()

    # Memory-specific methods

    async def get_by_user(
        self, user_id: str, scope: str | None = None, limit: int = 100
    ) -> list[Memory]:
        """Get memories by user.

        Args:
            user_id: User ID
            scope: Optional scope filter (working/persistent)
            limit: Max results

        Returns:
            List of memories
        """
        filters = {"user_id": user_id}
        if scope:
            filters["scope"] = scope

        return await self.list(limit=limit, filters=filters)

    async def update_access_stats(
        self, memory_id: UUID, client: str, *, count_as_adoption: bool = False
    ) -> None:
        """Update access statistics for one memory.

        Delegates to :meth:`bulk_update_access_stats` so the lock-ordered
        statement is the only write path for access stats (#1985).

        Args:
            memory_id: Memory ID
            client: Client name
            count_as_adoption: When True (issue #1046), also bump
                ``reference_count`` — the *adoption* signal recorded only when an
                agent deliberately fetches Layer-3 detail via ``reference()``.
                Surfacing call sites (recall top-k return, explore spreading
                activation) leave this False so adoption stays distinguishable
                from mere surfacing. ``access_count`` is bumped either way, so the
                invariant ``access_count >= reference_count`` always holds.
        """
        await self.bulk_update_access_stats(
            [memory_id], client, count_as_adoption=count_as_adoption
        )

    async def bulk_update_access_stats(
        self,
        memory_ids: Sequence[UUID],
        client: str,
        *,
        count_as_adoption: bool = False,
        delivered_ids: Collection[UUID] = (),
    ) -> dict[UUID, AccessStats]:
        """Bump access statistics for several memories in one lock-ordered UPDATE.

        Issue #1985: the rows are locked in ``id`` order through an ordered
        ``FOR UPDATE SKIP LOCKED`` subquery, so the statement never waits: a
        row another transaction holds is left out (not bumped this time) and
        missing from the result. Statistics are best-effort; never waiting is
        what keeps this write out of every deadlock cycle. Soft-deleted and
        unknown ids are skipped too. Runs in the caller's transaction; the
        caller commits.

        Updates per row:
            - access_count += 1
            - reference_count += 1 (only when count_as_adoption=True)
            - last_used_at = now
            - client appended to accessed_by_clients (once)
            - last_delivered_at = now and first_delivered_at kept or set to
              now (#3022): for every row with count_as_adoption=True (a
              reference() read ships content), otherwise only for the rows in
              ``delivered_ids``

        A ``Memory`` already loaded in this session gets the new values as
        committed state (no second UPDATE on the next flush).

        Args:
            memory_ids: Memories to bump (order and duplicates do not matter).
            client: Client name to record.
            count_as_adoption: Also bump ``reference_count`` (#1046).
            delivered_ids: #3022, surfacing writes only: the rows whose
                content this read shipped (a recall row with content). The
                others are bumped without the delivery stamp.

        Returns:
            Each updated memory's statistics after the bump, keyed by id (rows
            skipped as locked, deleted or unknown are absent).
        """
        ids = sorted(set(memory_ids))
        if not ids:
            return {}
        params: dict[str, Any] = {"ids": ids, "client": client, "now": utcnow()}
        if count_as_adoption:
            statement = ADOPTION_ACCESS_STATS_STATEMENT
        else:
            statement = ACCESS_STATS_STATEMENT
            params["delivered"] = sorted(set(delivered_ids))
        result = await self.db.execute(statement, params)
        updated: dict[UUID, AccessStats] = {}
        for memory_id, *values in result.all():
            stats = AccessStats(*values)
            updated[memory_id] = stats
            loaded = _loaded_memory(self.db, memory_id)
            if loaded is not None:
                set_committed_value(loaded, "access_count", stats.access_count)
                set_committed_value(loaded, "reference_count", stats.reference_count)
                set_committed_value(loaded, "last_used_at", stats.last_used_at)
                set_committed_value(loaded, "accessed_by_clients", stats.accessed_by_clients)
                set_committed_value(loaded, "first_delivered_at", stats.first_delivered_at)
                set_committed_value(loaded, "last_delivered_at", stats.last_delivered_at)
        logger.debug(
            "access_stats_updated",
            memory_count=len(updated),
            count_as_adoption=count_as_adoption,
        )
        return updated

    async def stamp_delivery(self, memory_ids: Sequence[UUID]) -> set[UUID]:
        """Record that these memories' content was shipped to a reader (#3022).

        The stamp alone — ``last_delivered_at`` = now, ``first_delivered_at``
        kept or set to now — with no access counter moved: for a read that
        does not count as an access (the user facts lane), and for the MCP
        recall tool, which stamps what its fitted reply carries after the
        access write ran (``MemoryService.record_delivery``). One lock-ordered
        ``FOR UPDATE SKIP LOCKED`` statement like the access statistics: it
        never waits, so a row another transaction holds is not stamped this
        time. Soft-deleted and unknown ids are skipped. Runs in the caller's
        transaction; the caller commits.

        Args:
            memory_ids: Memories whose content was shipped.

        Returns:
            The ids stamped.
        """
        ids = sorted(set(memory_ids))
        if not ids:
            return set()
        result = await self.db.execute(DELIVERY_STAMP_STATEMENT, {"ids": ids, "now": utcnow()})
        return {row[0] for row in result.all()}

    async def bulk_promote_to_persistent(
        self, memory_ids: Sequence[UUID], *, skip_locked: bool = False
    ) -> list[UUID]:
        """Promote several working memories to persistent, locking rows in id order.

        By default the statement waits for each row (Sleep and the legacy
        consolidation task must not silently skip a promotion). With
        ``skip_locked=True`` (recall's opportunistic promotion) a row another
        transaction holds is left as is and absent from the result, so the
        call never waits (#1985).

        Rows already persistent, soft-deleted or unknown are skipped. Runs in
        the caller's transaction; the caller commits and logs the promotion. A
        ``Memory`` already loaded in this session gets the new scope as
        committed state.

        Args:
            memory_ids: Candidate memories.
            skip_locked: Leave rows another transaction holds instead of waiting.

        Returns:
            The ids that were promoted, in id order.
        """
        ids = sorted(set(memory_ids))
        if not ids:
            return []
        statement = PROMOTE_SKIP_LOCKED_STATEMENT if skip_locked else PROMOTE_STATEMENT
        result = await self.db.execute(statement, {"ids": ids, "now": utcnow()})
        promoted: list[UUID] = []
        for memory_id, promoted_at in result.all():
            promoted.append(memory_id)
            loaded = _loaded_memory(self.db, memory_id)
            if loaded is not None:
                set_committed_value(loaded, "scope", "persistent")
                set_committed_value(loaded, "promoted_at", promoted_at)
        promoted.sort()
        logger.debug("memories_promoted_to_persistent", memory_count=len(promoted))
        return promoted

    async def promote_to_persistent(self, memory_id: UUID) -> None:
        """Promote one working memory to persistent.

        Delegates to :meth:`bulk_promote_to_persistent` so promotion has one
        lock-ordered write path (#1985).

        Args:
            memory_id: Memory ID
        """
        await self.bulk_promote_to_persistent([memory_id])

    async def get_by_resource_id(
        self,
        resource_id: str,
        context_id: UUID,
        user_id: str,
        *,
        include_linked: bool = False,
    ) -> Memory | None:
        """Find the newest active memory by external resource_id in a context.

        See ``list_by_resource_id``; this is its first row.
        """
        rows = await self.list_by_resource_id(
            resource_id, context_id, user_id, include_linked=include_linked, limit=1
        )
        return rows[0] if rows else None

    async def list_by_resource_id(
        self,
        resource_id: str,
        context_id: UUID,
        user_id: str,
        *,
        include_linked: bool = False,
        limit: int | None = None,
    ) -> list[Memory]:
        """Active memories with an external resource_id in a context, newest first.

        Uses the computed resource_id column (details->>'resource_id').

        Args:
            resource_id: External resource identifier
            context_id: Context UUID
            user_id: User ID (ownership check)
            include_linked: Also match a memory written by an account linked
                to ``user_id`` (#1803). Only for a context the caller reads as
                a linked owner — a private one; the caller decides. Accounts
                linked before #1803 may each hold a row for the same id, so an
                upsert replaces all of them, not only the newest.
            limit: At most this many rows.
        """
        from services.identity_link_service import owned_by

        author = owned_by(Memory.user_id, user_id) if include_linked else Memory.user_id == user_id
        query = (
            select(Memory)
            .where(
                Memory.resource_id == resource_id,
                Memory.context_id == context_id,
                author,
                Memory.deleted_at.is_(None),
            )
            .order_by(desc(Memory.created_at))
        )
        if limit is not None:
            query = query.limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    # Issue #886: the always-load read returns L1 (summary) + L2
    # (context_summary) + a few metadata fields only — never L3 (content /
    # details). Selecting just these columns keeps the every-turn load_pinned
    # path from fetching the potentially large content/details TEXT+JSONB it
    # would only discard. Order matches PinnedMemoryItem field access.
    _PINNED_COLUMNS = (
        Memory.id,
        Memory.summary,
        Memory.context_summary,
        Memory.type,
        Memory.importance,
        Memory.delivery_mode,
        Memory.created_at,
        # #1299: the per-memory binding filter matches rows by their own
        # context/type/source — cheap identifier columns, still no L3 load.
        Memory.context_id,
        Memory.source_type,
        # Tool guardrails: provenance for the load_guardrails payload
        # (authored_by_caller, updated_at) — identifier columns, still no L3.
        Memory.user_id,
        Memory.updated_at,
    )

    # Tool guardrails: the tool-triggered lane is L1 only (summary) — the
    # client hook injects the summary and never the L2 context_summary — plus
    # the projected ``details->'tool_trigger'`` object. Selecting the JSON path
    # keeps the rest of ``details`` and L3 ``content`` off the wire.
    _TOOL_TRIGGERED_COLUMNS = (
        Memory.id,
        Memory.summary,
        Memory.type,
        Memory.importance,
        Memory.delivery_mode,
        Memory.created_at,
        Memory.updated_at,
        Memory.context_id,
        Memory.source_type,
        Memory.user_id,
        Memory.details["tool_trigger"].label("tool_trigger"),
    )

    async def list_tool_triggered(
        self, workspace_id: UUID, context_id: UUID, limit: int
    ) -> tuple[list, int]:
        """Deterministic tool-guardrail set for a context (the ``load_guardrails`` lane).

        ``list_pinned``'s sibling: rows carrying ``details.tool_trigger``
        (``tool_triggered_predicate()``, backed by the partial index
        ``idx_memories_tool_trigger``), ordered ``importance DESC, created_at
        ASC, id ASC`` with the same ``limit + 1`` probe and exact-total
        contract. Two differences are deliberate:

        * the trust gate is UNCONDITIONAL — there is no ``trusted_only`` flag.
          A guardrail is injected into the model's context by a client hook
          without appearing in the chat (OWASP LLM01), so external-tier
          contexts and connector-ingested rows are never served from this
          lane, from any surface;
        * rows are L1 only (``_TOOL_TRIGGERED_COLUMNS``): no ``context_summary``,
          no ``content``, no ``details`` beyond the projected ``tool_trigger``.

        Never compiles or evaluates a stored pattern — the pattern is returned
        as data (``tests/utils/test_tool_trigger_regex.py`` pins this module
        against ``re.compile``).

        Args:
            workspace_id: Workspace isolation scope.
            context_id: Context whose guardrail set to load.
            limit: Hard cap on returned rows (bound; total may exceed it).

        Returns:
            ``(rows, total)`` — the bounded ordered partial rows and full count.
        """
        conditions = [
            Memory.workspace_id == workspace_id,
            Memory.context_id == context_id,
            tool_triggered_predicate(),
            Memory.deleted_at.is_(None),
            # The two-part trust gate of list_pinned(trusted_only=True),
            # hard-wired: context-level trust signal + row-level provenance.
            Memory.context_id.in_(
                select(Context.id).where(Context.trust_tier == CONTEXT_TRUST_TIER_TRUSTED)
            ),
            Memory.source_type != SOURCE_TYPE_CONNECTOR,
        ]
        result = await self.db.execute(
            select(*self._TOOL_TRIGGERED_COLUMNS)
            .where(*conditions)
            .order_by(desc(Memory.importance), Memory.created_at.asc(), Memory.id.asc())
            .limit(limit + 1)
        )
        rows = list(result.all())
        if len(rows) <= limit:
            return rows, len(rows)

        total = (
            await self.db.execute(select(func.count(Memory.id)).where(*conditions))
        ).scalar_one()
        return rows[:limit], total

    # #2334: the index lane is L1 only (summary) plus the identifier columns
    # the binding filter matches on — never context_summary, content or details.
    _INDEX_COLUMNS = (
        Memory.id,
        Memory.summary,
        Memory.type,
        Memory.created_at,
        Memory.updated_at,
        Memory.context_id,
        Memory.source_type,
        Memory.user_id,
    )

    async def list_session_index(
        self, workspace_id: UUID, context_id: UUID, limit: int
    ) -> tuple[list, int | None]:
        """A small context's whole live trusted set (``load_guardrails``' index lane, #2334).

        Live means not soft-deleted and not shadowed by a ``supersedes`` edge
        whose superseding memory is still alive (recall's default view; #3020:
        a link Sleep applied does not shadow, ``supersedes_edge_hides``). The
        trust gate is ``list_tool_triggered``'s, hard-wired. When at most
        ``limit`` rows match they come back newest first
        (``coalesce(updated_at, created_at) DESC, id DESC``) with their count;
        above it nothing is returned and no COUNT runs (no consumer reads the
        size of a context it gets no index for). The probe query carries no
        ORDER BY, so a large context costs one ``LIMIT limit + 1`` scan, never
        a COUNT or a sort of the whole context.

        Returns:
            ``(rows, len(rows))`` when at most ``limit`` rows match, else ``([], None)``.
        """
        from sqlalchemy import exists
        from sqlalchemy.orm import aliased

        from models.memory import EDGE_TYPE_SUPERSEDES, NeuralMemoryEdge, supersedes_edge_hides

        superseder = aliased(Memory)
        shadowed = exists(
            select(NeuralMemoryEdge.id)
            .join(superseder, superseder.id == NeuralMemoryEdge.src_id)
            .where(
                NeuralMemoryEdge.edge_type == EDGE_TYPE_SUPERSEDES,
                NeuralMemoryEdge.dst_id == Memory.id,
                superseder.deleted_at.is_(None),
                supersedes_edge_hides(),
            )
        )
        conditions = [
            Memory.workspace_id == workspace_id,
            Memory.context_id == context_id,
            Memory.deleted_at.is_(None),
            Memory.context_id.in_(
                select(Context.id).where(Context.trust_tier == CONTEXT_TRUST_TIER_TRUSTED)
            ),
            Memory.source_type != SOURCE_TYPE_CONNECTOR,
            ~shadowed,
        ]
        result = await self.db.execute(
            select(*self._INDEX_COLUMNS).where(*conditions).limit(limit + 1)
        )
        rows = list(result.all())
        if len(rows) <= limit:
            rows.sort(key=lambda r: (r.updated_at or r.created_at, r.id), reverse=True)
            return rows, len(rows)
        return [], None

    async def list_pinned(
        self, workspace_id: UUID, context_id: UUID, limit: int, *, trusted_only: bool = False
    ) -> tuple[list, int]:
        """Deterministic always-load set for a context (Issue #886).

        Returns up to ``limit`` always-delivery memories ordered by
        ``importance DESC, created_at ASC, id ASC`` — fully deterministic down
        to the ``id`` tie-break, so the same context yields the same ordered set
        every call. Also returns the total count of matching rows so the caller
        can report ``truncated`` / ``total_available`` without silent loss.

        Rows are partial (L1 + L2 + metadata only — see ``_PINNED_COLUMNS``); the
        L3 ``content`` / ``details`` are intentionally not loaded. Each row
        exposes the selected columns by name (``row.summary`` etc.).

        This is the deterministic counterpart to ``recall()``: no embedding, no
        Qdrant, no rerank — a plain indexed SQL scan (backed by the partial
        index ``idx_memories_delivery_always``).

        Args:
            workspace_id: Workspace isolation scope.
            context_id: Context whose pinned memories to load.
            limit: Hard cap on returned rows (bound; total may exceed it).

        Returns:
            ``(rows, total)`` — the bounded ordered partial rows and full count.
        """
        conditions = [
            Memory.workspace_id == workspace_id,
            Memory.context_id == context_id,
            # #1523: the shared pinned predicate — the same definition every
            # automated deleter excludes with, so this lane and their candidate
            # sets can never disagree on what "pinned" means.
            pinned_predicate(),
            Memory.deleted_at.is_(None),
        ]
        if trusted_only:
            # #1293: the bootstrap pinned lane is behaviour-establishing (OWASP
            # LLM01/LLM03, F2 invariant 3), so it must not surface the
            # external/connector-origin rows the recall lane already drops.
            # Mirror recall()'s two-part gate exactly: context-level trust signal
            # (connector contexts = 'external') + row-level defense-in-depth.
            conditions.append(
                Memory.context_id.in_(
                    select(Context.id).where(Context.trust_tier == CONTEXT_TRUST_TIER_TRUSTED)
                )
            )
            conditions.append(Memory.source_type != SOURCE_TYPE_CONNECTOR)
        # Fetch limit+1 so the common (untruncated) case needs a single query:
        # if we get <= limit rows, that count IS the exact total. Only when the
        # probe row appears (set exceeds the cap) do we pay for a COUNT to report
        # the true total_available. load_pinned runs every agent turn, so saving
        # the COUNT on the hot path matters.
        result = await self.db.execute(
            select(*self._PINNED_COLUMNS)
            .where(*conditions)
            .order_by(desc(Memory.importance), Memory.created_at.asc(), Memory.id.asc())
            .limit(limit + 1)
        )
        rows = list(result.all())
        if len(rows) <= limit:
            return rows, len(rows)

        total = (
            await self.db.execute(select(func.count(Memory.id)).where(*conditions))
        ).scalar_one()
        return rows[:limit], total
