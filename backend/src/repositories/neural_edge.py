"""Neural Memory Edge Repository (Issue #84 Phase 1).

Provides SQL-based CRUD operations for neural memory edges,
replacing NetworkX JSONB storage with normalized PostgreSQL tables.

Key Features:
    - Efficient edge CRUD with upsert semantics
    - SQL-based BFS traversal (replaces NetworkX)
    - Bulk operations for weight decay
    - Graph statistics calculation
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Select, and_, case, delete, desc, func, or_, select, tuple_, update
from sqlalchemy import cast as sa_cast
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from models.memory import (
    EDGE_ORIGIN_DECLARED,
    EDGE_ORIGIN_HEBBIAN,
    EDGE_ORIGIN_SEMANTIC,
    EDGE_SOURCE_SLEEP_SUPERSEDE_APPLY,
    EDGE_TYPE_NEURAL_ASSOCIATION,
    EDGE_TYPE_SUPERSEDES,
    Memory,
    NeuralMemoryEdge,
)
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)


# #1834: who an edge READ belongs to. A str is one account; a frozenset is an
# identity-link set (the accounts that own a private context together, see
# services.identity_link_service); None is no creator filter (shared contexts).
# Writes and deletes stay keyed by one account — a linked account must not be
# able to delete edges it did not write.
OwnerFilter = str | frozenset[str] | None


def owner_condition(user_id: str | frozenset[str]) -> ColumnElement[bool]:
    """``user_id`` as an edge-creator predicate (#1834)."""
    if isinstance(user_id, str):
        return NeuralMemoryEdge.user_id == user_id
    return NeuralMemoryEdge.user_id.in_(user_id)


def reads_parallel_rows(user_id: OwnerFilter) -> bool:
    """Whether a read for ``user_id`` can match two rows for one (src, dst).

    ``unique_edge`` is per account, so each account of an identity-link set
    may own a row for the same pair (#1867). One account never does, and the
    unfiltered shared-context read (None) keeps listing every creator's row.
    """
    return isinstance(user_id, frozenset) and len(user_id) > 1


# #1867: which of a pair's parallel rows a link-set read stands for — the
# strongest, then the most recently updated; ``id`` makes the pick total.
_STRONGEST_FIRST = (
    desc(NeuralMemoryEdge.weight),
    desc(NeuralMemoryEdge.last_updated),
    NeuralMemoryEdge.id,
)


def one_row_per_pair(
    user_id: OwnerFilter, conditions: list[ColumnElement[bool]]
) -> ColumnElement[bool]:
    """``conditions`` as one predicate that, for a link-set read, also keeps a
    single row per (src, dst) (#1867): the row ``_STRONGEST_FIRST`` ranks
    first among the rows that pass the filters. Otherwise the plain
    conjunction. Aggregates built on it count pairs, not rows (#1895)."""
    if not reads_parallel_rows(user_id):
        return and_(*conditions)
    ranked = (
        select(
            NeuralMemoryEdge.id,
            func.row_number()
            .over(
                partition_by=(NeuralMemoryEdge.src_id, NeuralMemoryEdge.dst_id),
                order_by=_STRONGEST_FIRST,
            )
            .label("rank"),
        )
        .where(and_(*conditions))
        .subquery()
    )
    return NeuralMemoryEdge.id.in_(select(ranked.c.id).where(ranked.c.rank == 1))


def _edges_matching(
    user_id: OwnerFilter, conditions: list[ColumnElement[bool]]
) -> Select[NeuralMemoryEdge]:
    """Edges matching ``conditions``, with one row per (src, dst) for a
    link-set read (see ``one_row_per_pair``)."""
    return select(NeuralMemoryEdge).where(one_row_per_pair(user_id, conditions))


def _pair_rows(
    user_id: str | frozenset[str],
    src_id: UUID,
    dst_id: UUID,
    workspace_id: str | None,
    context_id: str | None,
) -> Select[NeuralMemoryEdge]:
    """The rows ``user_id`` keeps from ``src_id`` to ``dst_id``, scoped to the
    workspace/context when given (``get_edge``)."""
    conditions = [
        owner_condition(user_id),
        NeuralMemoryEdge.src_id == src_id,
        NeuralMemoryEdge.dst_id == dst_id,
    ]
    if workspace_id:
        conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
    if context_id:
        conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))
    return select(NeuralMemoryEdge).where(and_(*conditions))


# #3018: which rows Hebbian learning may change. Evaluated on the EXISTING row
# (inside ON CONFLICT and in the prune DELETE), so the decision and the write
# are one statement.
EDGE_DISCOVERY_SOURCE = "sleep_edge_discovery"

# The highest weight tag co-occurrence seeding writes (4+ shared tags). A tag
# seed that co-recall has strengthened past it counts as a real connection
# for Sleep edge discovery (``services.sleep.edge_discovery``), while it keeps
# its ``source`` marker for the seeding idempotency guard (#3018).
TAG_COOCCURRENCE_SEED_MAX_WEIGHT = 0.4


def _hebbian_leaves_alone() -> ColumnElement[bool]:
    """An edge another producer owns whose columns a Hebbian update leaves
    alone, weight included: a ``supersedes`` edge whatever its origin, and an
    edge Sleep edge discovery confirmed (the discovery ``source`` marker
    whatever the origin — rows written before the origin column existed carry
    the default origin — or ``origin='semantic'`` with a type other than
    ``neural_association``). A declared edge is excluded: its weight keeps
    moving. A k-NN seed (``origin='semantic'``, ``neural_association``, no
    discovery marker) is not frozen."""
    source = func.coalesce(sa_cast(NeuralMemoryEdge.edge_metadata, JSONB)["source"].astext, "")
    return and_(
        NeuralMemoryEdge.origin != EDGE_ORIGIN_DECLARED,
        or_(
            NeuralMemoryEdge.edge_type == EDGE_TYPE_SUPERSEDES,
            source == EDGE_DISCOVERY_SOURCE,
            and_(
                NeuralMemoryEdge.origin == EDGE_ORIGIN_SEMANTIC,
                NeuralMemoryEdge.edge_type != EDGE_TYPE_NEURAL_ASSOCIATION,
            ),
        ),
    )


def sleep_applied_supersedes(edge: Any = NeuralMemoryEdge) -> ColumnElement[bool]:
    """A ``supersedes`` edge Sleep's supersede-apply phase wrote, still as it
    wrote it (#3020): origin ``semantic`` and ``metadata.source`` naming the
    phase. A row a person re-declared since (origin ``declared``) or a writer
    rewrote without the marker does not match. Works on an ``aliased`` edge."""
    return and_(
        edge.edge_type == EDGE_TYPE_SUPERSEDES,
        edge.origin == EDGE_ORIGIN_SEMANTIC,
        sa_cast(edge.edge_metadata, JSONB)["source"].astext == EDGE_SOURCE_SLEEP_SUPERSEDE_APPLY,
    )


def _producer_owned() -> ColumnElement[bool]:
    """An edge Hebbian learning never removes: a frozen one or a declared one."""
    return or_(NeuralMemoryEdge.origin == EDGE_ORIGIN_DECLARED, _hebbian_leaves_alone())


class NeuralEdgeRepository:
    """Repository for Neural Memory edge operations (Issue #84).

    Replaces NetworkX graph operations with SQL queries for:
    - 10x faster performance on large graphs (10k+ nodes)
    - Better concurrency (row-level locking)
    - Efficient BFS traversal (recursive CTEs)
    - GDPR compliance (CASCADE delete)
    """

    def __init__(self, db: AsyncSession):
        """Initialize repository with database session.

        Args:
            db: SQLAlchemy async session
        """
        self.db = db

    def _validate_isolation_params(self, workspace_id: str | None, context_id: str | None) -> None:
        """Validate workspace_id and context_id for 3-level isolation.

        Issue #273 H-2: Centralized validation to ensure all operations enforce isolation.

        Args:
            workspace_id: Workspace ID
            context_id: Context ID

        Raises:
            ValueError: If workspace_id or context_id is None
        """
        from config.constants import ERROR_MSG_2_LEVEL_ISOLATION

        if not workspace_id or not context_id:
            raise ValueError(
                ERROR_MSG_2_LEVEL_ISOLATION.format(workspace_id=workspace_id, context_id=context_id)
            )

    async def _validate_edge_context_invariant(
        self,
        src_id: UUID,
        dst_id: UUID,
        workspace_id_uuid: UUID,
        context_id_uuid: UUID,
    ) -> None:
        """Assert both endpoint memories live in the edge's (workspace, context).

        The invariant — ``edge.workspace_id == src.workspace_id == dst.workspace_id``
        AND ``edge.context_id == src.context_id == dst.context_id`` — was trusted
        across the write surface prior to this check but never enforced. PR #394
        added a read-path Memory-scope filter as defense in depth; this write-path
        assertion prevents violating rows from entering the table in the first
        place so the invariant can be relied on by downstream graph queries and
        by the GDPR CASCADE on context deletion.

        Fails closed: a missing endpoint — hard-deleted, never existed, OR
        soft-deleted (``Memory.deleted_at IS NOT NULL``) — is treated as a
        violation rather than a silent no-op. A cross-context write that
        cannot be validated is not a write we want to persist, and writing
        new edges to soft-deleted memories would defeat the soft-delete
        semantics the application relies on for undo and GDPR replay.

        Raises:
            ValueError: If either endpoint memory is missing, soft-deleted,
                or its ``(workspace_id, context_id)`` pair does not match
                the edge's.
        """
        stmt = select(Memory.id, Memory.workspace_id, Memory.context_id).where(
            Memory.id.in_([src_id, dst_id]),
            Memory.deleted_at.is_(None),
        )
        result = await self.db.execute(stmt)
        rows = {row.id: (row.workspace_id, row.context_id) for row in result.all()}

        for endpoint_name, endpoint_id in (("src", src_id), ("dst", dst_id)):
            row = rows.get(endpoint_id)
            if row is None:
                raise ValueError(
                    f"edge context invariant violated: {endpoint_name}_id={endpoint_id} "
                    f"memory not found (missing, deleted, or inaccessible in this session)"
                )
            mem_ws, mem_ctx = row
            if mem_ws != workspace_id_uuid or mem_ctx != context_id_uuid:
                raise ValueError(
                    f"edge context invariant violated: {endpoint_name}_id={endpoint_id} "
                    f"belongs to (workspace={mem_ws}, context={mem_ctx}), "
                    f"but edge is being created in "
                    f"(workspace={workspace_id_uuid}, context={context_id_uuid})"
                )

    # ========================================================================
    # Create / Update Operations
    # ========================================================================

    async def create_or_update_edge(
        self,
        user_id: str,
        src_id: UUID,
        dst_id: UUID,
        edge_type: str = "neural_association",
        weight: float = 0.0,
        confidence: float = 1.0,
        edge_metadata: dict | None = None,
        workspace_id: str | None = None,
        context_id: str | None = None,
        protect_declared_link: bool = False,
        return_fresh_edge: bool = True,
        *,
        origin: str = EDGE_ORIGIN_HEBBIAN,
    ) -> NeuralMemoryEdge:
        """Create or update an edge (upsert) with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id for isolation.

        Args:
            user_id: User identifier
            src_id: Source memory node ID
            dst_id: Destination memory node ID
            edge_type: Edge type (neural_association, related_to, etc.)
            weight: Hebbian weight (0.0-3.0)
            confidence: Confidence score (0.0-1.0)
            edge_metadata: Optional edge metadata
            workspace_id: Workspace ID (for 3-level isolation)
            context_id: Context ID (for 3-level isolation)
            protect_declared_link: When True, ON CONFLICT preserves the
                existing row's ``edge_type`` AND ``origin`` if it already
                has ``origin='declared'`` (only weight/confidence/metadata/
                last_updated update). Used by automated writers (edge
                discovery, ``GraphService.add_edge`` producers) so
                user-declared links survive automated retyping. Hebbian
                co-activation has its own, stricter rule in
                ``upsert_hebbian_edge`` (#3018). User-driven update_edge
                calls leave this False so an explicit type change still
                works. (Issue #457; pivoted to origin discriminator
                in #741 — the parameter name is retained for callsite
                stability but the predicate is now ``origin='declared'``,
                not ``edge_type='declared_link'``.)
            return_fresh_edge: When True (default), the returned ORM is
                refreshed from the DB so its Python attributes reflect what
                RETURNING actually wrote (Issue #458). Hot-path callers that
                discard the return value (GraphService.add_edge, Sleep
                edge_discovery) pass False to skip the extra SELECT.
            origin: Edge origin (``EDGE_ORIGIN_HEBBIAN`` default). On upsert,
                an existing non-hebbian origin is preserved against a
                non-``declared`` incoming origin — only ``hebbian`` rows can be
                given another origin by hebbian/semantic writers. An incoming
                ``declared`` origin always wins, regardless of the existing
                origin (#1406: user assertion outranks machine provenance).
                Sleep/declared writers should pass the explicit enum value.

        Returns:
            Created or updated edge. When ``return_fresh_edge=False`` the
            returned ORM may carry stale Python attributes from the session's
            identity map even though the DB row is correct — only safe to
            ignore the return value.

        Note:
            Uses PostgreSQL ON CONFLICT DO UPDATE for atomic upsert.
        """
        # Issue #273 Review: Enforce 3-level isolation (workspace_id/context_id required)
        if not workspace_id or not context_id:
            raise ValueError(
                f"create_or_update_edge() requires workspace_id and context_id for 3-level isolation. "
                f"Got workspace_id={workspace_id}, context_id={context_id}"
            )

        ws_uuid = UUID(workspace_id)
        ctx_uuid = UUID(context_id)
        await self._validate_edge_context_invariant(src_id, dst_id, ws_uuid, ctx_uuid)

        stmt = insert(NeuralMemoryEdge).values(
            user_id=user_id,
            src_id=src_id,
            dst_id=dst_id,
            edge_type=edge_type,
            weight=weight,
            confidence=confidence,
            edge_metadata=edge_metadata,
            workspace_id=ws_uuid,  # Required for 3-level isolation
            context_id=ctx_uuid,  # Required for 3-level isolation
            origin=origin,
            created_at=utcnow(),
            last_updated=utcnow(),
        )

        # Issue #457 / #741: user-asserted ("declared") links must survive
        # Hebbian retyping. After #741 the predicate pivots from
        # edge_type=='declared_link' to origin=='declared': a row with
        # origin='declared' represents a user-asserted link, so both its
        # edge_type and origin are preserved across a hebbian co-activation
        # upsert. weight/confidence/metadata/last_updated still update so
        # co-activation can strengthen user-declared links.
        if protect_declared_link:
            edge_type_set = case(
                (
                    NeuralMemoryEdge.origin == EDGE_ORIGIN_DECLARED,
                    NeuralMemoryEdge.edge_type,
                ),
                else_=stmt.excluded.edge_type,
            )
        else:
            edge_type_set = stmt.excluded.edge_type

        # Sticky origin: semantic and declared edges survive a Hebbian
        # co-recall upsert; only existing hebbian rows can be overwritten.
        # Without this, a runtime co-recall would silently demote sleep-
        # discovered edges back into the decay loop. This also enforces the
        # symmetric arm of the protect_declared_link CASE above — when the
        # existing row has origin='declared', its origin is preserved
        # alongside its edge_type, keeping the two columns co-managed.
        #
        # Issue #1406: an INCOMING user-asserted 'declared' origin outranks any
        # existing machine provenance — user assertion beats machine guess. When
        # ingest-time k-NN seeding has already linked a near-duplicate pair with
        # origin='semantic', a later remember(supersedes=...) declaration must
        # land the edge as origin='declared', otherwise the sticky-origin arm
        # below would preserve 'semantic' and leave the declared supersede
        # outside the #457/#741 protect_declared_link shield. The existing
        # hebbian-cannot-overwrite guarantee is unchanged: a hebbian incoming
        # origin never matches this arm and still falls through to the sticky
        # arm (existing non-hebbian preserved).
        origin_set = case(
            (stmt.excluded.origin == EDGE_ORIGIN_DECLARED, stmt.excluded.origin),
            (NeuralMemoryEdge.origin != EDGE_ORIGIN_HEBBIAN, NeuralMemoryEdge.origin),
            else_=stmt.excluded.origin,
        )

        stmt = stmt.on_conflict_do_update(
            constraint="unique_edge",  # (user_id, src_id, dst_id)
            set_={
                "edge_type": edge_type_set,
                "weight": stmt.excluded.weight,
                "confidence": stmt.excluded.confidence,
                "metadata": stmt.excluded.metadata,
                "origin": origin_set,
                "last_updated": utcnow(),
                # #1852: created_at is "when the edge became this type". An
                # existing semantic / co-activation link that a later
                # remember(supersedes=...) or create_edge(overwrite=True)
                # retypes is dated at the retype, so changes_since's
                # ``superseded`` event (keyed on created_at) lands in the
                # window it happened in instead of the one the first link did.
                # A same-type upsert (a Hebbian re-touch) keeps the date.
                "created_at": case(
                    (edge_type_set != NeuralMemoryEdge.edge_type, utcnow()),
                    else_=NeuralMemoryEdge.created_at,
                ),
            },
        ).returning(NeuralMemoryEdge)

        result = await self.db.execute(stmt)
        edge = result.scalar_one()

        # Issue #458: ON CONFLICT DO UPDATE ... RETURNING delivers the post-
        # update row, but when the same primary key is in SQLAlchemy's
        # identity map (e.g. a prior get_edge or a prior call in the same
        # session) scalar_one() returns the cached ORM instance with stale
        # Python attributes. Refresh so callers that read the return value
        # see what RETURNING actually wrote. Hot-path writers that discard
        # the return (Hebbian, Sleep edge_discovery) skip this extra SELECT.
        if return_fresh_edge:
            await self.db.refresh(edge)

        logger.debug(
            "edge_upserted",
            user_id=user_id,
            src_id=str(src_id),
            dst_id=str(dst_id),
            weight=weight,
        )

        return edge

    async def upsert_hebbian_edge(
        self,
        user_id: str,
        src_id: UUID,
        dst_id: UUID,
        weight: float,
        confidence: float = 1.0,
        edge_metadata: dict[str, Any] | None = None,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> bool:
        """Write a Hebbian co-activation update for one directed pair (#3018).

        A missing edge is created as ``origin='hebbian'``,
        ``edge_type='neural_association'`` with the given values. On an
        existing row the rule is decided by that row, inside the
        ``ON CONFLICT`` clause (no read-then-write window):

        - an edge another producer owns and that is not declared (see
          ``_hebbian_leaves_alone``) is left exactly as it is, ``last_updated``
          included;
        - a declared edge gets the new weight; its type, origin, confidence,
          metadata and creation time stay;
        - a seed (k-NN ``origin='semantic'`` association, tag co-occurrence)
          or a hebbian row gets the new weight and confidence and keeps its
          metadata, so a tag seed keeps its ``source`` marker.

        ``create_or_update_edge(protect_declared_link=...)`` is the shared
        upsert of the other automated writers and keeps its own rule.

        Returns:
            True when a row was inserted or updated, False when the existing
            row belongs to another producer and was left alone.
        """
        if not workspace_id or not context_id:
            raise ValueError(
                f"upsert_hebbian_edge() requires workspace_id and context_id for 3-level "
                f"isolation. Got workspace_id={workspace_id}, context_id={context_id}"
            )
        ws_uuid = UUID(workspace_id)
        ctx_uuid = UUID(context_id)
        await self._validate_edge_context_invariant(src_id, dst_id, ws_uuid, ctx_uuid)

        now = utcnow()
        stmt = insert(NeuralMemoryEdge).values(
            user_id=user_id,
            src_id=src_id,
            dst_id=dst_id,
            edge_type=EDGE_TYPE_NEURAL_ASSOCIATION,
            weight=weight,
            confidence=confidence,
            edge_metadata=edge_metadata,
            workspace_id=ws_uuid,
            context_id=ctx_uuid,
            origin=EDGE_ORIGIN_HEBBIAN,
            created_at=now,
            last_updated=now,
        )
        declared = NeuralMemoryEdge.origin == EDGE_ORIGIN_DECLARED
        # Only a hebbian row takes the Hebbian type; every other row keeps its own.
        edge_type_set = case(
            (NeuralMemoryEdge.origin == EDGE_ORIGIN_HEBBIAN, stmt.excluded.edge_type),
            else_=NeuralMemoryEdge.edge_type,
        )
        stmt = stmt.on_conflict_do_update(
            constraint="unique_edge",  # (user_id, src_id, dst_id)
            set_={
                "edge_type": edge_type_set,
                "weight": stmt.excluded.weight,
                "confidence": case(
                    (declared, NeuralMemoryEdge.confidence),
                    else_=stmt.excluded.confidence,
                ),
                # origin and metadata are not in the SET list: an update keeps them.
                "last_updated": now,
                "created_at": case(
                    (edge_type_set != NeuralMemoryEdge.edge_type, now),
                    else_=NeuralMemoryEdge.created_at,
                ),
            },
            # A row the WHERE refuses is locked but not updated and not returned.
            where=~_hebbian_leaves_alone(),
        ).returning(NeuralMemoryEdge.id)

        written = (await self.db.execute(stmt)).scalar_one_or_none() is not None
        logger.debug(
            "hebbian_edge_upserted" if written else "hebbian_edge_left_to_its_producer",
            user_id=user_id,
            src_id=str(src_id),
            dst_id=str(dst_id),
            weight=weight,
        )
        return written

    async def prune_hebbian_edge(
        self,
        user_id: str,
        src_id: UUID,
        dst_id: UUID,
        *,
        weight: float | None = None,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> bool:
        """Remove a weak edge on behalf of Hebbian learning (#3018).

        Deletes the row only when it is a seed or a hebbian row: an edge
        another producer owns (``_producer_owned``) is never removed
        by Hebbian learning. When ``weight`` is given and the row is a
        declared edge, its weight takes that value instead (a declared edge's
        weight keeps moving with co-recall; it is just never pruned).

        Returns:
            True when the row was deleted.
        """
        self._validate_isolation_params(workspace_id, context_id)
        pair = [
            NeuralMemoryEdge.user_id == user_id,
            NeuralMemoryEdge.src_id == src_id,
            NeuralMemoryEdge.dst_id == dst_id,
            NeuralMemoryEdge.workspace_id == UUID(cast(str, workspace_id)),
            NeuralMemoryEdge.context_id == UUID(cast(str, context_id)),
        ]
        deleted = (
            await self.db.execute(
                delete(NeuralMemoryEdge)
                .where(*pair, ~_producer_owned())
                .returning(NeuralMemoryEdge.id)
            )
        ).scalar_one_or_none() is not None
        if deleted:
            logger.debug(
                "hebbian_edge_pruned", user_id=user_id, src_id=str(src_id), dst_id=str(dst_id)
            )
            return True
        if weight is not None:
            await self.db.execute(
                update(NeuralMemoryEdge)
                .where(*pair, NeuralMemoryEdge.origin == EDGE_ORIGIN_DECLARED)
                .values(weight=max(0.0, weight), last_updated=utcnow())
            )
        return False

    async def create_edge_if_absent(
        self,
        user_id: str,
        src_id: UUID,
        dst_id: UUID,
        edge_type: str,
        weight: float,
        confidence: float = 1.0,
        workspace_id: str | None = None,
        context_id: str | None = None,
        *,
        origin: str = EDGE_ORIGIN_HEBBIAN,
        edge_metadata: dict[str, Any] | None = None,
    ) -> NeuralMemoryEdge | None:
        """Create an edge only if no edge exists for (user_id, src_id, dst_id).

        Uses ``ON CONFLICT DO NOTHING`` on the ``unique_edge`` constraint, so
        existing edges — regardless of their ``edge_type`` — are preserved.

        This is the canonical path for **synthetic / seed edges** (k-NN
        cold-start seeding, tag co-occurrence, etc.) where we must not
        overwrite Hebbian-learned edges via upsert.

        Args:
            edge_metadata: Optional JSON metadata stored on the row's
                ``metadata`` column. The tag-cooccurrence seed path (#741)
                uses this to stamp ``{"source": "tag_cooccurrence"}`` on
                otherwise-hebbian rows so the original edge-type discriminator
                stays recoverable post-merge to ``neural_association``.

        Returns:
            The newly created NeuralMemoryEdge, or ``None`` if an edge
            already existed (TOCTOU-safe: no race window).
        """
        # Issue #273 Review: Enforce 3-level isolation
        if not workspace_id or not context_id:
            raise ValueError(
                f"create_edge_if_absent() requires workspace_id and context_id for "
                f"3-level isolation. Got workspace_id={workspace_id}, context_id={context_id}"
            )

        ws_uuid = UUID(workspace_id)
        ctx_uuid = UUID(context_id)
        await self._validate_edge_context_invariant(src_id, dst_id, ws_uuid, ctx_uuid)

        stmt = (
            insert(NeuralMemoryEdge)
            .values(
                user_id=user_id,
                src_id=src_id,
                dst_id=dst_id,
                edge_type=edge_type,
                weight=weight,
                confidence=confidence,
                workspace_id=ws_uuid,
                context_id=ctx_uuid,
                origin=origin,
                edge_metadata=edge_metadata,
                created_at=utcnow(),
                last_updated=utcnow(),
            )
            .on_conflict_do_nothing(constraint="unique_edge")
            .returning(NeuralMemoryEdge)
        )

        result = await self.db.execute(stmt)
        edge = result.scalar_one_or_none()

        if edge is not None:
            logger.debug(
                "edge_inserted_if_absent",
                user_id=user_id,
                src_id=str(src_id),
                dst_id=str(dst_id),
                edge_type=edge_type,
            )

        return edge

    async def update_edge_weight(
        self,
        user_id: str,
        src_id: UUID,
        dst_id: UUID,
        new_weight: float,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> NeuralMemoryEdge | None:
        """Update edge weight (Hebbian learning) with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id filtering.

        Args:
            user_id: User identifier
            src_id: Source node ID
            dst_id: Destination node ID
            new_weight: New weight value (0.0-3.0)
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            Updated edge or None if not found

        Raises:
            ValueError: If workspace_id or context_id is None (Issue #273 H-2)
        """
        # Issue #273 H-2: Enforce workspace_id/context_id for 3-level isolation
        self._validate_isolation_params(workspace_id, context_id)

        conditions = [
            NeuralMemoryEdge.user_id == user_id,
            NeuralMemoryEdge.src_id == src_id,
            NeuralMemoryEdge.dst_id == dst_id,
        ]

        # Single Collection Migration: Add workspace and context filters
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        stmt = (
            select(NeuralMemoryEdge)
            .where(and_(*conditions))
            .with_for_update()  # Row-level lock for concurrent updates
        )

        result = await self.db.execute(stmt)
        edge = result.scalar_one_or_none()

        if not edge:
            return None

        edge.weight = max(0.0, min(3.0, new_weight))  # Clamp to [0.0, 3.0]
        edge.last_updated = utcnow()

        logger.debug(
            "edge_weight_updated",
            user_id=user_id,
            src_id=str(src_id),
            dst_id=str(dst_id),
            old_weight=edge.weight,
            new_weight=new_weight,
        )

        return edge

    # ========================================================================
    # Read Operations
    # ========================================================================

    async def get_edge(
        self,
        user_id: str | frozenset[str],
        src_id: UUID,
        dst_id: UUID,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> NeuralMemoryEdge | None:
        """Get single edge with optional 3-level isolation.

        One account owns at most one row per pair (``unique_edge``). An
        identity-link set can own one per account (#1867); the read then
        returns the strongest, most recently updated row instead of raising
        ``MultipleResultsFound``.

        Args:
            user_id: User identifier, or the identity-link set of a read
            src_id: Source node ID
            dst_id: Destination node ID
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            Edge or None if not found
        """
        stmt = _pair_rows(user_id, src_id, dst_id, workspace_id, context_id)
        if reads_parallel_rows(user_id):
            result = await self.db.execute(stmt.order_by(*_STRONGEST_FIRST).limit(1))
            return result.scalars().first()
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_pairs_edges(
        self, keys: Collection[tuple[str, UUID, UUID, UUID, UUID]]
    ) -> list[NeuralMemoryEdge]:
        """Every row each key names, for many pairs in one statement (#2508).

        Each key is ``(user_id, src_id, dst_id, workspace_id, context_id)``:
        one account's row for one pair (at most one, ``unique_edge``), held to
        that pair's workspace and context, so a page spanning contexts is
        still one query. Several accounts' rows for one pair are one key per
        account; :meth:`get_edge` would stand the strongest in for them
        (#1867). Strongest first.

        Args:
            keys: The (account, pair, scope) tuples to read

        Returns:
            Every row a key names, empty when there are no keys
        """
        if not keys:
            return []
        stmt = select(NeuralMemoryEdge).where(
            tuple_(
                NeuralMemoryEdge.user_id,
                NeuralMemoryEdge.src_id,
                NeuralMemoryEdge.dst_id,
                NeuralMemoryEdge.workspace_id,
                NeuralMemoryEdge.context_id,
            ).in_(list(dict.fromkeys(keys)))
        )
        result = await self.db.execute(stmt.order_by(*_STRONGEST_FIRST))
        return list(result.scalars().all())

    async def get_outgoing_edges(
        self,
        user_id: OwnerFilter,
        src_id: UUID,
        min_weight: float = 0.0,
        edge_types: list[str] | None = None,
        limit: int | None = None,
        workspace_id: str | None = None,
        context_id: str | None = None,
        *,
        origin: str | None = None,
        metadata_source: str | None = None,
    ) -> list[NeuralMemoryEdge]:
        """Get outgoing edges from a node with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id filtering.

        ``user_id`` is optional and mirrors the signature of ``get_all_edges`` /
        ``get_stats`` / ``get_top_connected_nodes``: ``None`` returns all
        creators' outgoing edges within the resolved (workspace_id, context_id)
        scope (shared-context reads where authorization is enforced upstream
        by ``PermissionService``); a concrete value keeps the prior
        creator-scoped behavior (private-context or owner-only reads).

        Args:
            user_id: Optional creator filter. ``None`` returns all creators'
                edges in the workspace+context.
            src_id: Source node ID
            min_weight: Minimum edge weight threshold
            edge_types: Filter by edge types
            limit: Maximum edges to return
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)
            origin: Optional origin filter (#741). Pass ``EDGE_ORIGIN_DECLARED``
                to fetch user-asserted links, etc. Mirrors the post-#741 pivot
                where edge_type='declared_link' is replaced by
                origin='declared'.
            metadata_source: Optional filter on ``edge_metadata['source']``
                (#741). Pushed into SQL via ``metadata::jsonb ->> 'source'``
                so high-degree nodes (many co-activation edges) don't pull
                thousands of rows into Python just to scan for a metadata
                marker. Used by the tag-cooccurrence idempotency guard which
                pairs ``origin=EDGE_ORIGIN_HEBBIAN`` +
                ``metadata_source='tag_cooccurrence'`` + ``limit=1`` for an
                O(1) early-out. ``edge_metadata`` is stored as ``JSON``
                rather than ``JSONB`` (see ``models/memory.py``), so the
                cast is applied here at query time.

        Returns:
            List of outgoing edges sorted by weight descending

        Raises:
            ValueError: If workspace_id or context_id is None (Issue #273 H-2)
        """
        # Issue #273 H-2: Enforce workspace_id/context_id for 3-level isolation
        self._validate_isolation_params(workspace_id, context_id)

        conditions = [
            NeuralMemoryEdge.src_id == src_id,
            NeuralMemoryEdge.weight >= min_weight,
        ]
        if user_id is not None:
            conditions.append(owner_condition(user_id))

        # Single Collection Migration: Add workspace and context filters
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        if origin is not None:
            conditions.append(NeuralMemoryEdge.origin == origin)

        if metadata_source is not None:
            # JSON → JSONB cast at query time so we can use the ->> operator
            # via SQLAlchemy's astext accessor. Equivalent SQL:
            #   metadata::jsonb ->> 'source' = :metadata_source
            conditions.append(
                sa_cast(NeuralMemoryEdge.edge_metadata, JSONB)["source"].astext == metadata_source
            )

        if edge_types:
            conditions.append(NeuralMemoryEdge.edge_type.in_(edge_types))

        # #1867: a link-set read gets one row per pair, so ``limit`` counts pairs.
        stmt = _edges_matching(user_id, conditions).order_by(desc(NeuralMemoryEdge.weight))

        if limit:
            stmt = stmt.limit(limit)

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def get_incoming_edges(
        self,
        user_id: OwnerFilter,
        dst_id: UUID,
        min_weight: float = 0.0,
        edge_types: list[str] | None = None,
        limit: int | None = None,
        workspace_id: str | None = None,
        context_id: str | None = None,
        *,
        origin: str | None = None,
        metadata_source: str | None = None,
    ) -> list[NeuralMemoryEdge]:
        """Get incoming edges to a node with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id filtering.

        ``user_id`` is optional and mirrors the signature of ``get_all_edges`` /
        ``get_stats`` / ``get_top_connected_nodes``: ``None`` returns all
        creators' incoming edges within the resolved (workspace_id, context_id)
        scope (shared-context reads where authorization is enforced upstream
        by ``PermissionService``); a concrete value keeps the prior
        creator-scoped behavior (private-context or owner-only reads).

        Args:
            user_id: Optional creator filter. ``None`` returns all creators'
                edges in the workspace+context.
            dst_id: Destination node ID
            min_weight: Minimum edge weight threshold
            edge_types: Filter by edge types
            limit: Maximum edges to return
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)
            origin: Optional origin filter (#741). Mirrors the kwarg on
                ``get_outgoing_edges``.
            metadata_source: Optional filter on ``edge_metadata['source']``
                (#741). Mirrors the kwarg on ``get_outgoing_edges`` for
                symmetry; same SQL-level ``metadata::jsonb ->> 'source'``
                push-down semantics apply.

        Returns:
            List of incoming edges sorted by weight descending

        Raises:
            ValueError: If workspace_id or context_id is None (Issue #273 H-2)
        """
        # Issue #273 H-2: Enforce workspace_id/context_id for 3-level isolation
        self._validate_isolation_params(workspace_id, context_id)

        conditions = [
            NeuralMemoryEdge.dst_id == dst_id,
            NeuralMemoryEdge.weight >= min_weight,
        ]
        if user_id is not None:
            conditions.append(owner_condition(user_id))

        # Single Collection Migration: Add workspace and context filters
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        if origin is not None:
            conditions.append(NeuralMemoryEdge.origin == origin)

        if metadata_source is not None:
            # See get_outgoing_edges() for the JSON→JSONB cast rationale.
            conditions.append(
                sa_cast(NeuralMemoryEdge.edge_metadata, JSONB)["source"].astext == metadata_source
            )

        if edge_types:
            conditions.append(NeuralMemoryEdge.edge_type.in_(edge_types))

        # #1867: a link-set read gets one row per pair, so ``limit`` counts pairs.
        stmt = _edges_matching(user_id, conditions).order_by(desc(NeuralMemoryEdge.weight))

        if limit:
            stmt = stmt.limit(limit)

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def get_all_edges(
        self,
        user_id: OwnerFilter = None,
        min_weight: float = 0.0,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> list[NeuralMemoryEdge]:
        """Get all edges in a context with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id filtering.
        Issue #383: ``user_id`` is now optional — when ``None``, all edges in the
        workspace+context are returned regardless of creator (shared context
        mode). When set, results are restricted to that creator (private context
        mode or creator-scoped admin paths).

        Args:
            user_id: Optional creator filter. ``None`` returns all edges in
                the workspace+context (use for shared-context reads where
                authorization is enforced upstream).
            min_weight: Minimum edge weight threshold
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            List of edges in the context that pass the creator filter.

        Raises:
            ValueError: If workspace_id or context_id is None (Issue #273 H-2)
        """
        # Issue #273 H-2: Enforce workspace_id/context_id for 3-level isolation
        self._validate_isolation_params(workspace_id, context_id)

        conditions = [NeuralMemoryEdge.weight >= min_weight]
        if user_id is not None:
            conditions.append(owner_condition(user_id))

        # Single Collection Migration: Use workspace_id/context_id for filtering
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        # #1867: one row per pair for a link-set read.
        stmt = _edges_matching(user_id, conditions)

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    # ========================================================================
    # Graph Traversal (BFS - replaces NetworkX)
    # ========================================================================

    async def get_neighbors(
        self,
        user_id: str,
        node_id: UUID,
        max_hops: int = 1,
        min_weight: float = 0.0,
        limit: int | None = None,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> list[tuple[UUID, float, int]]:
        """BFS traversal to find connected nodes with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id filtering.

        Args:
            user_id: User identifier
            node_id: Starting node ID
            max_hops: Maximum traversal depth
            min_weight: Minimum edge weight threshold
            limit: Maximum nodes to return
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            List of (node_id, cumulative_weight, hop_distance) tuples
            sorted by cumulative_weight descending

        Raises:
            ValueError: If workspace_id or context_id is None, or max_hops exceeds limit (Issue #273 H-2, M-5)

        Performance:
            - O(N + E) where N=nodes, E=edges in subgraph
            - Uses row-level locking for concurrency
            - 10x faster than NetworkX for large graphs
        """
        # Issue #273 H-2: Enforce workspace_id/context_id for 3-level isolation
        self._validate_isolation_params(workspace_id, context_id)

        # Issue #273 M-5: Validate max_hops to prevent memory exhaustion
        from config.constants import MAX_GRAPH_DEPTH

        if max_hops < 1:
            raise ValueError(f"max_hops must be >= 1, got {max_hops}")
        if max_hops > MAX_GRAPH_DEPTH:
            raise ValueError(
                f"max_hops {max_hops} exceeds maximum allowed depth {MAX_GRAPH_DEPTH}. "
                f"This limit prevents memory exhaustion during graph traversal."
            )

        visited: dict[UUID, tuple[float, int]] = {}
        queue: list[tuple[UUID, float, int]] = [(node_id, 1.0, 0)]

        while queue:
            current_id, current_weight, current_hop = queue.pop(0)

            # Skip if already visited
            if current_id in visited:
                continue

            # Record visit (exclude starting node from results)
            if current_id != node_id:
                visited[current_id] = (current_weight, current_hop)

            # Stop *expanding* once we have reached the max traversal depth.
            # The node at current_hop is still recorded above (it is within
            # max_hops); we just do not enqueue its neighbours. Guarding the
            # expansion rather than the recording is what makes max_hops=1
            # return direct neighbours, matching the documented contract.
            # (Previously the depth guard ``current_hop >= max_hops`` fired
            # *before* recording, so max_hops=1 returned [] and direct
            # neighbours only surfaced at max_hops>=2 — an off-by-one.)
            if current_hop >= max_hops:
                continue

            # Get outgoing edges with 3-level isolation
            outgoing = await self.get_outgoing_edges(
                user_id=user_id,
                src_id=current_id,
                min_weight=min_weight,
                workspace_id=workspace_id,
                context_id=context_id,
            )

            # Add neighbors to queue with decayed weight
            # Issue #273 L-2: Use constant instead of magic number
            from config.constants import SPREAD_DECAY

            for edge in outgoing:
                if edge.dst_id not in visited:
                    new_weight = current_weight * edge.weight * SPREAD_DECAY
                    queue.append((edge.dst_id, new_weight, current_hop + 1))

        # Convert to sorted list
        results = [(node_id, weight, hop) for node_id, (weight, hop) in visited.items()]
        results.sort(key=lambda x: x[1], reverse=True)

        return results[:limit] if limit else results

    # ========================================================================
    # Bulk Operations
    # ========================================================================

    async def bulk_decay_weights(
        self,
        user_id: str,
        decay_factor: float = 0.95,
        *,
        only_origin: str | None = None,
    ) -> int:
        """Apply exponential decay to all edge weights (Issue #84 Phase 1).

        Args:
            user_id: User identifier
            decay_factor: Multiplicative decay (0.95 = 5% decay)
            only_origin: When set, only edges with this origin are decayed.
                Pass ``EDGE_ORIGIN_HEBBIAN`` to skip semantic edges during
                Hebbian maintenance cycles.

        Returns:
            Number of edges updated

        Formula:
            w_new = w_old * decay_factor
        """
        stmt = select(NeuralMemoryEdge).where(NeuralMemoryEdge.user_id == user_id)
        if only_origin is not None:
            stmt = stmt.where(NeuralMemoryEdge.origin == only_origin)
        stmt = stmt.with_for_update()

        result = await self.db.execute(stmt)
        edges = list(result.scalars().all())

        count = 0
        for edge in edges:
            edge.weight = edge.weight * decay_factor
            edge.last_updated = utcnow()
            count += 1

        logger.info(
            "bulk_decay_applied", user_id=user_id, edges_updated=count, only_origin=only_origin
        )
        return count

    async def prune_weak_edges(
        self,
        user_id: str,
        weight_threshold: float = 0.01,
        *,
        only_origin: str | None = None,
    ) -> int:
        """Remove edges below weight threshold.

        Args:
            user_id: User identifier
            weight_threshold: Minimum weight to keep
            only_origin: When set, only edges with this origin are pruned.
                Pass ``EDGE_ORIGIN_HEBBIAN`` to preserve semantic edges
                during Hebbian maintenance cycles.

        Returns:
            Number of edges deleted
        """
        conds = [
            NeuralMemoryEdge.user_id == user_id,
            NeuralMemoryEdge.weight < weight_threshold,
        ]
        if only_origin is not None:
            conds.append(NeuralMemoryEdge.origin == only_origin)
        stmt = delete(NeuralMemoryEdge).where(and_(*conds))

        result = cast(CursorResult[Any], await self.db.execute(stmt))
        deleted_count = result.rowcount or 0

        logger.info(
            "weak_edges_pruned",
            user_id=user_id,
            threshold=weight_threshold,
            deleted=deleted_count,
            only_origin=only_origin,
        )

        return deleted_count

    # ========================================================================
    # Statistics & Metrics
    # ========================================================================

    async def get_stats(
        self,
        user_id: OwnerFilter = None,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> dict[str, int | float]:
        """Get graph statistics for a context with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id filtering.
        Issue #383: ``user_id`` is now optional — ``None`` aggregates over all
        creators in the workspace+context (shared context), otherwise restricts
        to that single creator (private context).

        **Caller contract**: ``workspace_id`` and ``context_id`` are **always**
        required (enforced by ``_validate_isolation_params`` below). The
        ``user_id`` axis is the only optional one. "All edges authored by this
        user across all contexts" is NOT a supported use case for this method —
        that access pattern would bypass the 3-level isolation and is rejected
        by the validator.

        Args:
            user_id: Optional creator filter. ``None`` aggregates over all
                creators in the workspace+context.
            workspace_id: Workspace ID (required for isolation)
            context_id: Context ID (required for isolation)

        Returns:
            Dictionary with graph metrics:
                - total_edges: Total edge count (pairs, for an identity-link
                  set whose accounts each own a row for one pair — #1895)
                - avg_weight: Average edge weight
                - max_weight: Maximum edge weight
                - min_weight: Minimum edge weight

        Raises:
            ValueError: If workspace_id or context_id is None (Issue #273 H-2)
        """
        # Issue #273 H-2: Enforce workspace_id/context_id for 3-level isolation
        self._validate_isolation_params(workspace_id, context_id)

        # Build conditions
        conditions: list = []
        if user_id is not None:
            conditions.append(owner_condition(user_id))

        # Single Collection Migration: Use workspace_id/context_id for filtering
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        # #1895: a link-set read aggregates over one row per pair (the
        # strongest), so the numbers agree with the edge list; one account and
        # the unfiltered shared-context read keep the plain conjunction.
        matching = one_row_per_pair(user_id, conditions)

        # Count edges
        count_stmt = select(func.count(NeuralMemoryEdge.id)).where(matching)
        count_result = await self.db.execute(count_stmt)
        total_edges = count_result.scalar() or 0

        if total_edges == 0:
            return {
                "total_edges": 0,
                "avg_weight": 0.0,
                "max_weight": 0.0,
                "min_weight": 0.0,
            }

        # Aggregate statistics
        stats_stmt = select(
            func.avg(NeuralMemoryEdge.weight).label("avg_weight"),
            func.max(NeuralMemoryEdge.weight).label("max_weight"),
            func.min(NeuralMemoryEdge.weight).label("min_weight"),
        ).where(matching)

        stats_result = await self.db.execute(stats_stmt)
        stats_row = stats_result.one()

        return {
            "total_edges": total_edges,
            "avg_weight": float(stats_row.avg_weight or 0.0),
            "max_weight": float(stats_row.max_weight or 0.0),
            "min_weight": float(stats_row.min_weight or 0.0),
        }

    async def get_node_degree(
        self, user_id: str | frozenset[str], node_id: UUID
    ) -> tuple[int, int]:
        """Get node degree (in-degree, out-degree).

        Args:
            user_id: User identifier, or the identity-link set of a read
            node_id: Memory node ID

        Returns:
            Tuple of (in_degree, out_degree)
        """
        # #1867: for a link set, two accounts' rows for one pair are one edge —
        # count the distinct neighbours instead of the rows.
        if reads_parallel_rows(user_id):
            in_count = func.count(func.distinct(NeuralMemoryEdge.src_id))
            out_count = func.count(func.distinct(NeuralMemoryEdge.dst_id))
        else:
            in_count = out_count = func.count(NeuralMemoryEdge.id)

        # Count incoming edges
        in_stmt = select(in_count).where(
            and_(
                owner_condition(user_id),
                NeuralMemoryEdge.dst_id == node_id,
            )
        )
        in_result = await self.db.execute(in_stmt)
        in_degree = in_result.scalar() or 0

        # Count outgoing edges
        out_stmt = select(out_count).where(
            and_(
                owner_condition(user_id),
                NeuralMemoryEdge.src_id == node_id,
            )
        )
        out_result = await self.db.execute(out_stmt)
        out_degree = out_result.scalar() or 0

        return (in_degree, out_degree)

    async def get_top_connected_nodes(
        self,
        user_id: OwnerFilter = None,
        limit: int = 10,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> list[tuple[UUID, int]]:
        """Get most connected nodes (highest total degree).

        Single Collection Migration: Added workspace_id/context_id for filtering.
        Issue #383: ``user_id`` is now optional — ``None`` aggregates across all
        creators in the workspace+context (shared context mode).

        Args:
            user_id: Optional creator filter. ``None`` = all creators.
            limit: Number of top nodes to return
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            List of (node_id, total_degree) tuples sorted by degree descending.
            For an identity-link set the degree counts distinct neighbours, so
            a pair both accounts own a row for counts once (#1895).

        Raises:
            ValueError: If workspace_id or context_id is None (Issue #273 H-2).
                Mirrors the guard on sibling read methods so ``user_id=None``
                cannot devolve into an unscoped full-table aggregation
                (Copilot catch on PR #394 loop 2).
        """
        # Issue #273 H-2 / Issue #383: Enforce workspace_id/context_id even when
        # user_id is None (shared-context mode) — without both, the shared mode
        # would aggregate across tenants.
        self._validate_isolation_params(workspace_id, context_id)

        # Build filter conditions
        conditions: list = []
        if user_id is not None:
            conditions.append(owner_condition(user_id))
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        # Union of src_id and dst_id with counts, as an explicit subquery: the
        # implicit ``CompoundSelect.c`` shortcut is gone in SQLAlchemy 2.1 (#1695).
        # #1895: for a link set, two accounts' rows for one pair are one edge —
        # count the distinct neighbours instead of the rows, as
        # ``get_node_degree`` does.
        if reads_parallel_rows(user_id):
            out_count = func.count(func.distinct(NeuralMemoryEdge.dst_id))
            in_count = func.count(func.distinct(NeuralMemoryEdge.src_id))
        else:
            out_count = in_count = func.count()

        degrees = (
            select(
                NeuralMemoryEdge.src_id.label("node_id"),
                out_count.label("degree"),
            )
            .where(and_(*conditions))
            .group_by(NeuralMemoryEdge.src_id)
            .union_all(
                select(
                    NeuralMemoryEdge.dst_id.label("node_id"),
                    in_count.label("degree"),
                )
                .where(and_(*conditions))
                .group_by(NeuralMemoryEdge.dst_id)
            )
        ).subquery()

        # Aggregate union results
        final_stmt = (
            select(
                degrees.c.node_id,
                func.sum(degrees.c.degree).label("total_degree"),
            )
            .group_by(degrees.c.node_id)
            .order_by(desc("total_degree"))
            .limit(limit)
        )

        result = await self.db.execute(final_stmt)
        return [(row.node_id, row.total_degree) for row in result.all()]

    # ========================================================================
    # Delete Operations
    # ========================================================================

    async def delete_edge(
        self,
        user_id: str,
        src_id: UUID,
        dst_id: UUID,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> bool:
        """Delete a single edge with optional 3-level isolation.

        Args:
            user_id: User identifier
            src_id: Source node ID
            dst_id: Destination node ID
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            True if deleted, False if not found
        """
        conditions = [
            NeuralMemoryEdge.user_id == user_id,
            NeuralMemoryEdge.src_id == src_id,
            NeuralMemoryEdge.dst_id == dst_id,
        ]

        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        stmt = delete(NeuralMemoryEdge).where(and_(*conditions))

        result = cast(CursorResult[Any], await self.db.execute(stmt))
        deleted = (result.rowcount or 0) > 0

        if deleted:
            logger.debug("edge_deleted", user_id=user_id, src_id=str(src_id), dst_id=str(dst_id))

        return deleted

    async def delete_node_edges(
        self,
        user_id: str,
        node_id: UUID,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> int:
        """Delete all edges connected to a node with 3-level isolation.

        Single Collection Migration: Added workspace_id and context_id filtering.

        Args:
            user_id: User identifier
            node_id: Node ID to delete edges for
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            Number of edges deleted

        Raises:
            ValueError: If workspace_id or context_id is None (Issue #273 H-2)
        """
        # Issue #273 H-2: Enforce workspace_id/context_id for 3-level isolation
        self._validate_isolation_params(workspace_id, context_id)

        conditions = [
            NeuralMemoryEdge.user_id == user_id,
            or_(
                NeuralMemoryEdge.src_id == node_id,
                NeuralMemoryEdge.dst_id == node_id,
            ),
        ]

        # Single Collection Migration: Add workspace and context filters
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        stmt = delete(NeuralMemoryEdge).where(and_(*conditions))

        result = cast(CursorResult[Any], await self.db.execute(stmt))
        deleted_count = result.rowcount or 0

        logger.info(
            "node_edges_deleted",
            user_id=user_id,
            node_id=str(node_id),
            count=deleted_count,
            workspace_id=workspace_id,
            context_id=context_id,
        )

        return deleted_count

    async def delete_nodes_edges(
        self,
        user_id: str,
        node_ids: list[UUID],
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> int:
        """``delete_node_edges`` for many nodes in ONE statement (#1941 bulk forget).

        Same isolation (user, workspace, context) as the single-node form.
        """
        self._validate_isolation_params(workspace_id, context_id)
        if not node_ids:
            return 0
        conditions = [
            NeuralMemoryEdge.user_id == user_id,
            or_(
                NeuralMemoryEdge.src_id.in_(node_ids),
                NeuralMemoryEdge.dst_id.in_(node_ids),
            ),
        ]
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))
        result = cast(
            CursorResult[Any],
            await self.db.execute(delete(NeuralMemoryEdge).where(and_(*conditions))),
        )
        deleted_count = result.rowcount or 0
        logger.info(
            "nodes_edges_deleted",
            user_id=user_id,
            nodes=len(node_ids),
            count=deleted_count,
            workspace_id=workspace_id,
            context_id=context_id,
        )
        return deleted_count

    async def delete_nodes_edges_any_user(
        self,
        *,
        node_ids: list[UUID],
        workspace_id: str,
        context_id: str,
    ) -> int:
        """``delete_nodes_edges`` without the user condition (#3091, turn retention).

        A removed row loses every edge at it, whoever's graph holds the edge:
        a private context can hold rows of its creator and of a linked
        account, and edges have no foreign key to ``memories``. Still scoped
        to the workspace and the context. Empty ``node_ids`` issues no
        statement.
        """
        self._validate_isolation_params(workspace_id, context_id)
        if not node_ids:
            return 0
        result = cast(
            CursorResult[Any],
            await self.db.execute(
                delete(NeuralMemoryEdge).where(
                    NeuralMemoryEdge.workspace_id == UUID(workspace_id),
                    NeuralMemoryEdge.context_id == UUID(context_id),
                    or_(
                        NeuralMemoryEdge.src_id.in_(node_ids),
                        NeuralMemoryEdge.dst_id.in_(node_ids),
                    ),
                )
            ),
        )
        deleted_count = result.rowcount or 0
        logger.info(
            "nodes_edges_deleted_any_user",
            nodes=len(node_ids),
            count=deleted_count,
            workspace_id=workspace_id,
            context_id=context_id,
        )
        return deleted_count

    async def delete_sleep_applied_edges(self, node_id: UUID, user_id: str) -> int:
        """Delete ``user_id``'s Sleep-applied ``supersedes`` edges at ``node_id`` (#3020).

        Dedup's merge calls it for the loser before :meth:`transfer_edges`. Such
        a link was decided for its own pair (a judge's verdict on both texts);
        moved onto the winner it would link a pair nobody judged, could make
        two memories supersede each other, and its run's rollback would no
        longer find it. Deleting it leaves both remaining memories visible.
        Every scope: the edge is the user's and the node is going away.

        Returns:
            The number of edges deleted.
        """
        result = await self.db.execute(
            delete(NeuralMemoryEdge)
            .where(
                NeuralMemoryEdge.user_id == user_id,
                or_(NeuralMemoryEdge.src_id == node_id, NeuralMemoryEdge.dst_id == node_id),
                sleep_applied_supersedes(),
            )
            .execution_options(synchronize_session="fetch")
        )
        deleted = cast(CursorResult[Any], result).rowcount or 0
        if deleted:
            logger.info("sleep_applied_edges_deleted", node=str(node_id), count=deleted)
        return deleted

    async def transfer_edges(
        self,
        from_node_id: UUID,
        to_node_id: UUID,
        user_id: str,
        workspace_id: str | None = None,
        context_id: str | None = None,
    ) -> int:
        """Transfer all edges from one node to another.

        Issue #101: Used by Sleep Maintenance dedup/merge to reassign
        edges from a merged (loser) memory to the winner memory.
        Self-loops (where the edge would connect to_node to itself) are deleted.

        Args:
            from_node_id: Source node (loser being merged)
            to_node_id: Target node (winner keeping edges)
            user_id: User identifier
            workspace_id: Workspace ID (for isolation)
            context_id: Context ID (for isolation)

        Returns:
            Number of edges transferred
        """
        self._validate_isolation_params(workspace_id, context_id)

        transferred = 0

        # Get all edges connected to from_node
        conditions = [
            NeuralMemoryEdge.user_id == user_id,
            or_(
                NeuralMemoryEdge.src_id == from_node_id,
                NeuralMemoryEdge.dst_id == from_node_id,
            ),
        ]
        if workspace_id:
            conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
        if context_id:
            conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))

        stmt = select(NeuralMemoryEdge).where(and_(*conditions))
        result = await self.db.execute(stmt)
        edges = list(result.scalars().all())

        for edge in edges:
            new_src = to_node_id if edge.src_id == from_node_id else edge.src_id
            new_dst = to_node_id if edge.dst_id == from_node_id else edge.dst_id

            # Skip self-loops
            if new_src == new_dst:
                await self.db.delete(edge)
                continue

            # Check for conflicting edge (unique_edge constraint).
            #
            # The DB `unique_edge` UNIQUE constraint covers
            # `(user_id, src_id, dst_id)` only — NOT `edge_type`
            # (see `models/memory.py` UniqueConstraint definition and
            # alembic migration `d18bcb6512e2_add_unique_edge_constraint_*`).
            # Including `edge_type` here previously caused #428: a transfer
            # that produced (C, B, related_to) when (C, B, depends_on) already
            # existed was reported as "no conflict" by this 4-col check, then
            # rejected by the DB 3-col constraint as IntegrityError, aborting
            # the entire sleep run on contexts where any such pair existed.
            #
            # If the existing edge has a different `edge_type`, the
            # weight-based winner-keeping logic below still applies (one
            # edge per (src, dst) pair, matching DB semantics).
            conflict_conditions = [
                NeuralMemoryEdge.user_id == user_id,
                NeuralMemoryEdge.src_id == new_src,
                NeuralMemoryEdge.dst_id == new_dst,
            ]
            if workspace_id:
                conflict_conditions.append(NeuralMemoryEdge.workspace_id == UUID(workspace_id))
            if context_id:
                conflict_conditions.append(NeuralMemoryEdge.context_id == UUID(context_id))
            conflict_stmt = select(NeuralMemoryEdge).where(and_(*conflict_conditions))
            conflict_result = await self.db.execute(conflict_stmt)
            existing_edge = conflict_result.scalar_one_or_none()

            if existing_edge and existing_edge.id != edge.id:
                # Origin-aware conflict resolution (#725). A non-hebbian edge
                # (semantic/declared) must not be displaced by a hebbian one
                # regardless of weight, mirroring the sticky-upsert guard in
                # create_or_update_edge (#722). Only same-origin-tier conflicts
                # fall back to the weight tie-break (heavier wins, existing on
                # tie — preserving the pre-#725 behavior). Declared and semantic
                # share the non-hebbian tier here, so neither can lose to a
                # hebbian edge; declared-vs-semantic merges are resolved by
                # weight, which is acceptable for the dedup-merge path.
                existing_is_hebbian = existing_edge.origin == EDGE_ORIGIN_HEBBIAN
                incoming_is_hebbian = edge.origin == EDGE_ORIGIN_HEBBIAN

                if existing_is_hebbian and not incoming_is_hebbian:
                    keep_incoming = True
                elif not existing_is_hebbian and incoming_is_hebbian:
                    keep_incoming = False
                else:
                    keep_incoming = edge.weight > existing_edge.weight

                if keep_incoming:
                    await self.db.delete(existing_edge)
                    # Flush the DELETE before re-pointing the incoming edge onto
                    # the now-freed (new_src, new_dst) slot. Without this the
                    # unit-of-work can emit the UPDATE before the DELETE, both
                    # rows momentarily occupy the (user_id, src_id, dst_id)
                    # unique_edge key, and Postgres raises UniqueViolationError.
                    # flush() (not commit()) keeps the caller's tx boundary.
                    await self.db.flush()
                    edge.src_id = new_src
                    edge.dst_id = new_dst
                    edge.last_updated = utcnow()
                    transferred += 1
                else:
                    await self.db.delete(edge)
                continue

            # Update edge to point to winner
            edge.src_id = new_src
            edge.dst_id = new_dst
            edge.last_updated = utcnow()
            transferred += 1

        logger.info(
            "edges_transferred",
            from_node=str(from_node_id),
            to_node=str(to_node_id),
            count=transferred,
        )

        return transferred

    async def delete_semantic_edges_for_dead_pairs(self) -> int:
        """Delete origin='semantic' edges whose src or dst memory is soft-deleted.

        Monthly hygiene for semantic edges, which are exempt from the Hebbian
        decay/prune loop and so need their own dead-endpoint sweep. Iterates
        per user_id so the DELETE transaction stays scoped to one tenant at a
        time, bounding lock width on multi-tenant deployments. The
        ``memories.deleted_at`` column is unindexed — Postgres falls back to a
        sequential scan, tolerable at monthly cadence below ~1M rows.

        Returns:
            Total number of edges deleted across all users.
        """
        user_ids = (
            (
                await self.db.execute(
                    select(NeuralMemoryEdge.user_id)
                    .where(NeuralMemoryEdge.origin == EDGE_ORIGIN_SEMANTIC)
                    .distinct()
                )
            )
            .scalars()
            .all()
        )

        total = 0
        for user_id in user_ids:
            sub_dead = select(Memory.id).where(Memory.deleted_at.is_not(None)).scalar_subquery()
            stmt = delete(NeuralMemoryEdge).where(
                and_(
                    NeuralMemoryEdge.user_id == user_id,
                    NeuralMemoryEdge.origin == EDGE_ORIGIN_SEMANTIC,
                    or_(
                        NeuralMemoryEdge.src_id.in_(sub_dead),
                        NeuralMemoryEdge.dst_id.in_(sub_dead),
                    ),
                )
            )
            result = cast(CursorResult[Any], await self.db.execute(stmt))
            total += result.rowcount or 0
        return total

    async def delete_all_edges(self, user_id: str) -> int:
        """Delete all edges for a user (graph reset).

        Args:
            user_id: User identifier

        Returns:
            Number of edges deleted
        """
        stmt = delete(NeuralMemoryEdge).where(NeuralMemoryEdge.user_id == user_id)

        result = cast(CursorResult[Any], await self.db.execute(stmt))
        deleted_count = result.rowcount or 0

        logger.warning("all_edges_deleted", user_id=user_id, count=deleted_count)

        return deleted_count
