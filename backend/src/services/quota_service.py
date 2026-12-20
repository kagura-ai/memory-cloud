"""Quota Service for Plan Tier Enforcement.

Issue #149: Implements quota checking and feature gating for Free/Basic/Pro plans.

Responsibilities:
- Check memory quotas before creating memories
- Check feature access (reranking, OAuth, Memory Agent)
- Check multi-workspace restrictions
- Provide quota status and warnings
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from config.plan_tiers import (
    PLAN_TIERS,
    feature_denied_message,
    get_plan_tier,
    has_feature,
    quota_gate_details,
    upgrade_tier_holding,
)
from db.redis import get_cache, incrby_counter
from models.auth import (
    Context,
    UsageStats,
    Workspace,
    WorkspaceInvitation,
    WorkspaceMember,
)
from services import daily_limit_reset
from services.effective_quota_service import EffectiveQuotaService
from services.memory_counts import (
    count_live_memories,
    count_live_memories_among,
    count_live_turns,
    count_live_turns_among,
)
from services.plan_headroom import (
    MEMORIES,
    MEMORIES_PER_DAY,
    QuotaReading,
    memory_cap_remedies,
    record_quota_reading,
    turn_cap_remedies,
)
from utils.datetime import next_utc_midnight_iso, utcnow
from utils.exceptions import FeatureNotAvailableError, QuotaExceededError, RedisError
from utils.logger import get_logger

logger = get_logger(__name__)

# Issue #1549: the day counter is keyed by UTC date, so a key outlives its day
# by at most this TTL (the date in the key keeps stale counters inert).
_MEMORIES_PER_DAY_TTL = 86400


@dataclass(frozen=True)
class DailyReservation:
    """What one ``reserve_memories_per_day`` call added to the daily counter:
    the exact Redis key (the UTC day the reservation read) and the amount."""

    key: str
    count: int


# Background undo tasks for reservations whose caller was cancelled mid-way;
# held here so they are not garbage-collected before they run.
_PENDING_UNDO: set[asyncio.Task[Any]] = set()


def _undo_when_settled(increment: asyncio.Future[int], key: str, count: int) -> None:
    """Take ``count`` back off ``key`` once ``increment`` has landed (#1873).

    For a reservation whose caller was cancelled while the INCRBY was in
    flight: the caller never learns whether it was charged and writes
    nothing, so the charge is undone in the background. Best-effort.
    """

    def _undo(done: asyncio.Future[int]) -> None:
        if done.cancelled() or done.exception() is not None:
            return  # nothing was added

        async def _decrement() -> None:
            try:
                await incrby_counter(key, -count, ttl=_MEMORIES_PER_DAY_TTL)
            except RedisError as e:
                logger.warning("memories_per_day_release_failed", count=count, error=str(e))

        # (after a TTL-bookkeeping failure the INCRBY may have landed too;
        # that case is not refunded — an over-count is the safe direction)
        task = asyncio.ensure_future(_decrement())
        _PENDING_UNDO.add(task)
        task.add_done_callback(_PENDING_UNDO.discard)

    increment.add_done_callback(_undo)


async def _refund(key: str, count: int, workspace_id: UUID) -> None:
    """Take a refused reservation back off the counter. Never raises."""
    try:
        await incrby_counter(key, -count)
    except RedisError as e:
        logger.warning(
            "memories_per_day_release_failed",
            workspace_id=str(workspace_id),
            count=count,
            error=str(e),
        )


def _int_or_zero(value: object) -> int:
    """A bonus column as an ``int``; an unflushed ``None`` (or a non-int) is 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _memories_per_day_key(workspace_id: UUID, today: date) -> str:
    return f"quota:workspace:{workspace_id}:memories:{today.isoformat()}"


def _turns_per_day_key(workspace_id: UUID, today: date) -> str:
    """#3091: the stored-turn day counter, apart from the memory one."""
    return f"quota:workspace:{workspace_id}:turns:{today.isoformat()}"


def _context_cap_upgrade_tier(workspace: Workspace, needed: int) -> str | None:
    """First tier above the workspace's whose context cap, with the kept
    ``addon_context_bonus``, holds ``needed`` contexts; ``None`` when none
    does (#1644, #3111: the bonus stays on a change between paid plans).

    Lives out here, not inline in ``check_context_creation_allowed``, so that
    function still resolves the cap ONLY through
    ``workspace.effective_max_contexts`` — naming the raw tier field inside it
    is what ``tests/api/test_context_quota_consistency.py`` forbids, because
    raw addition bypasses the zero-floor clamp.
    """
    return upgrade_tier_holding(
        "max_contexts_per_workspace",
        workspace.plan_name,
        needed,
        bonus=workspace.addon_context_bonus,
    )


class QuotaService:
    """Service for checking quotas and feature access based on plan tiers.

    Issue #149: Plan tier enforcement.
    """

    def __init__(self, db: AsyncSession):
        """Initialize quota service.

        Args:
            db: Database session
        """
        self.db = db

    # ========================================================================
    # Memory Quota Checks
    # ========================================================================

    async def check_memory_quota(
        self,
        workspace_id: UUID,
        raise_on_exceeded: bool = False,
        *,
        replacing: Collection[UUID] = (),
    ) -> tuple[bool, str | None]:
        """Check if workspace can create more memories.

        Args:
            workspace_id: Workspace ID
            raise_on_exceeded: If True, raise QuotaExceededError instead of returning False
            replacing: The rows this write replaces (``update_memory`` by
                external_id writes the new row, then forgets these). Those
                still live in this workspace are left out of the count, so a
                replacement at the limit is allowed; one that is gone already
                makes no room.

        Returns:
            Tuple of (can_create, error_message)

        Raises:
            QuotaExceededError: If raise_on_exceeded=True and quota exceeded
        """
        # Issue #273 H-5: Add row-level locking to prevent race conditions
        # Get workspace with plan limits (with FOR UPDATE lock)
        workspace_result = await self.db.execute(
            select(Workspace)
            .where(Workspace.id == workspace_id)
            .with_for_update()  # Lock workspace row during quota check
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            error = f"Workspace {workspace_id} not found"
            if raise_on_exceeded:
                raise QuotaExceededError(error)
            return False, error

        # The workspace's live memory count — the same definition the plan page,
        # the capacity lock and the downgrade check use (#1946). The former
        # member-user_id JOIN counted a member's memories from their other
        # workspaces too and refused remember before the limit was reached.
        # Note: This count is still subject to TOCTOU race conditions between check and insert.
        #       For strict enforcement, consider adding a database CHECK constraint.
        # The rows this write replaces are counted in the same statement,
        # under the workspace row lock: a row another request forgot meanwhile
        # is in neither number, so it cannot make room twice.
        if replacing:
            current_count, replaced = await count_live_memories_among(
                self.db, workspace_id, replacing
            )
        else:
            current_count, replaced = await count_live_memories(self.db, workspace_id), 0
        counted = current_count - replaced

        # No zero-count shortcut (#1939): a tier whose memory_limit is 0 must
        # refuse the first memory too, so the limit is always read.
        # Issue #238: Use effective quotas (base + addons)
        effective_quota_service = EffectiveQuotaService(self.db)
        effective_quotas = await effective_quota_service.get_effective_quotas(workspace_id)
        memory_limit = effective_quotas["memory_limit"]

        # #2615: the count this write leaves (its own row included, the rows
        # it replaces left out) for the plan headroom notice of an MCP write;
        # a no-op on every other path.
        record_quota_reading(
            MEMORIES,
            QuotaReading(
                workspace_id=workspace_id,
                used=counted + 1 if counted < memory_limit else current_count,
                limit=memory_limit,
                plan=workspace.plan_name,
            ),
        )

        def _refuse() -> tuple[bool, str | None]:
            error = (
                f"Memory quota exceeded. "
                f"Current: {current_count}, Limit: {memory_limit} ({workspace.plan_name} plan + addons)"
            )
            logger.warning(
                "memory_quota_exceeded",
                workspace_id=str(workspace_id),
                current=current_count,
                limit=memory_limit,
                plan=workspace.plan_name,
            )
            if raise_on_exceeded:
                # #3022: typed like every other cap. #3111: the upgrade path is
                # the first higher tier whose base plus the kept add-on and
                # referral bonus holds this write; ``upgrade`` is among the
                # remedies exactly when there is one. The review count is
                # added where the caller is known (after the lock is
                # released), never here.
                upgrade = upgrade_tier_holding(
                    "memory_limit",
                    workspace.plan_name,
                    counted + 1,
                    bonus=_int_or_zero(workspace.addon_memory_bonus)
                    + _int_or_zero(workspace.referral_memory_bonus),
                )
                raise QuotaExceededError(
                    error,
                    **quota_gate_details(
                        workspace.plan_name,
                        "memories",
                        current=current_count,
                        limit=memory_limit,
                        required_plan=upgrade,
                    ),
                    remedies=memory_cap_remedies(workspace.plan_name, upgrade=upgrade is not None),
                )
            return False, error

        # Check against effective limit
        if counted >= memory_limit:
            return _refuse()

        return True, None

    async def check_turn_quota(
        self,
        workspace_id: UUID,
        raise_on_exceeded: bool = False,
        *,
        replacing: Collection[UUID] = (),
    ) -> tuple[bool, str | None]:
        """Check if the workspace can store one more conversation turn (#3091).

        The twin of :meth:`check_memory_quota` for the stored-turn pool: the
        same ``workspaces ... FOR UPDATE`` (one lock for both pools), the live
        turn rows against ``turn_memory_limit``. The lock is held to the
        caller's commit; the guards of ``services.turn_store`` rely on it
        (a guard waits for a turn write in flight and counts its row), so it
        must not be replaced by a count without the lock. No headroom reading.

        Args:
            workspace_id: Workspace ID
            raise_on_exceeded: If True, raise QuotaExceededError instead of returning False
            replacing: The rows this write replaces; those that are live turn
                rows of this workspace are left out of the count.

        Returns:
            Tuple of (can_create, error_message)

        Raises:
            QuotaExceededError: ``quota_type="turn_memories"`` when the pool is full.
        """
        workspace = (
            await self.db.execute(
                select(Workspace).where(Workspace.id == workspace_id).with_for_update()
            )
        ).scalar_one_or_none()
        if not workspace:
            error = f"Workspace {workspace_id} not found"
            if raise_on_exceeded:
                raise QuotaExceededError(error)
            return False, error

        if replacing:
            current_count, replaced = await count_live_turns_among(self.db, workspace_id, replacing)
        else:
            current_count, replaced = await count_live_turns(self.db, workspace_id), 0
        counted = current_count - replaced

        effective_quotas = await EffectiveQuotaService(self.db).get_effective_quotas(workspace_id)
        limit = effective_quotas["turn_memory_limit"]

        def _refuse() -> tuple[bool, str | None]:
            error = (
                f"Turn storage is full ({current_count}/{limit}). Nothing was stored. "
                "Stored turns past their retention period are removed daily; deleting stored "
                "turns or a shorter retention period makes room."
            )
            logger.warning(
                "turn_quota_exceeded",
                workspace_id=str(workspace_id),
                current=current_count,
                limit=limit,
                plan=workspace.plan_name,
            )
            if raise_on_exceeded:
                # The memory cap's rule (#3111): the first higher tier that
                # holds this turn (the pool has no bonus), and its remedies
                # (never ``wait``).
                upgrade = upgrade_tier_holding(
                    "turn_memory_limit", workspace.plan_name, counted + 1, bonus=0
                )
                raise QuotaExceededError(
                    error,
                    **quota_gate_details(
                        workspace.plan_name,
                        "turn_memories",
                        current=current_count,
                        limit=limit,
                        required_plan=upgrade,
                    ),
                    remedies=turn_cap_remedies(workspace.plan_name, upgrade=upgrade is not None),
                )
            return False, error

        if counted >= limit:
            return _refuse()
        return True, None

    async def check_memories_per_day(
        self,
        workspace_id: UUID,
        count: int = 1,
        *,
        raise_on_exceeded: bool = False,
        _reserved: list[DailyReservation] | None = None,
    ) -> tuple[bool, str | None]:
        """Reserve ``count`` memory creations against today's daily quota (#1549).

        Redis counter ``quota:workspace:{workspace_id}:memories:{YYYY-MM-DD}``
        (UTC day, 24h TTL). Read-then-reserve is racy, so this RESERVES first:
        INCRBY ``count``; if the new total exceeds
        ``Workspace.effective_memories_per_day`` the same amount is decremented
        back and the request is refused. Concurrent overshoot is therefore
        bounded to one batch, and a refused batch is never partially charged.

        Which writes are charged (every path that creates a user-visible
        memory row):

        - ``MemoryService.remember`` (count=1) — MCP ``remember``, REST
          ``POST /memory/remember`` and the *create* half of
          ``update_memory(external_id=...)`` all funnel through it.
        - ``ResourceIndexer.process_incremental`` — connector / ``ingest_events``
          / resource ingest; charged once per batch, up front, with
          ``count = number of upsert doc_ids not yet indexed`` (a re-sync of
          known docs is free); a batch that does not fit is left untouched and
          the indexer job re-queues it for the next UTC midnight. It reserves
          through ``reserve_memories_per_day`` and gives back the share of the
          events it runs again: all of it when the batch rolls back, the rest
          of the batch when it stops at a busy lock (#2904).

        Not charged (they mutate or copy rows the workspace already created):
        ``MemoryService._update_in_place`` / ``patch_memory`` /
        ``_upsert_by_external_id`` when it replaces an existing external_id,
        ``ContextService.merge_contexts`` (copies rows into the target
        context), ``api.routes.admin`` context recovery (restores rows from
        Qdrant), Sleep / consolidation / promotion (``services.sleep``,
        ``neural`` — they only re-scope, merge or soft-delete existing rows)
        and agent bootstrap (read-only).

        A reservation is not refunded if the write fails later (validation,
        DB error): a failed attempt costs one unit, like an MCP call does.
        The exceptions are the indexer batch above and the atomic batch
        (``MemoryService.remember_many``, #1873): it reserves ``count=len(items)`` once through
        ``reserve_memories_per_day`` — this same gate, reporting what was
        actually added — and, when it rolls back, returns exactly that with
        ``release_memories_per_day``.
        Redis unavailable → fail-open with a warning log, exactly like
        ``RateLimitMiddleware._check_daily_quota`` (``RedisError`` caught).

        Args:
            workspace_id: Workspace ID
            count: Memories about to be created (a batch reserves all at once)
            raise_on_exceeded: If True, raise QuotaExceededError instead of
                returning False
            _reserved: Private to ``reserve_memories_per_day``: receives what
                this call really added to the counter (nothing on fail-open).

        Returns:
            Tuple of (can_create, error_message)

        Raises:
            QuotaExceededError: If raise_on_exceeded=True and the reservation
                does not fit. ``details`` carries ``quota_type="memories_per_day"``,
                ``limit``, ``used_today``, ``requested`` and ``resets_at``.
        """

        async def _refuse(
            workspace: Workspace, used_today: int, limit: int, resets_at: str
        ) -> tuple[bool, str | None]:
            error = (
                f"Daily memory-creation quota exceeded. "
                f"Limit: {limit}/day ({workspace.plan_name} plan), "
                f"created today: {used_today}, requested: {count}. "
                f"Resets at {resets_at}."
            )
            logger.warning(
                "memories_per_day_exceeded",
                workspace_id=str(workspace_id),
                used_today=used_today,
                requested=count,
                limit=limit,
                plan=workspace.plan_name,
            )
            if raise_on_exceeded:
                raise QuotaExceededError(
                    error,
                    **quota_gate_details(
                        workspace.plan_name,
                        "memories_per_day",
                        current=used_today,
                        limit=limit,
                        # #3111: a tier holding the whole request on top of
                        # today's count, with the kept add-on.
                        required_plan=upgrade_tier_holding(
                            "memories_per_day",
                            workspace.plan_name,
                            used_today + count,
                            bonus=workspace.addon_memories_per_day_bonus,
                        ),
                        resets_at=resets_at,
                    ),
                    # #1644: ``used_today`` is the legacy name for ``current``
                    # and stays beside it; ``requested`` is quota-specific.
                    used_today=used_today,
                    requested=count,
                    # #3260: ``resets_left`` / ``reset_hint`` while the
                    # workspace has daily limit resets (one SELECT of the
                    # owner's row, on the refusal only); nothing otherwise.
                    **await daily_limit_reset.refusal_details(
                        self.db, workspace, utcnow(), used_today=used_today
                    ),
                )
            return False, error

        return await self._reserve_daily(
            workspace_id,
            count,
            key_for=_memories_per_day_key,
            limit_attr="effective_memories_per_day",
            extra_for=daily_limit_reset.extra_today,
            headroom=MEMORIES_PER_DAY,
            redis_failed_event="memories_per_day_redis_failed",
            refuse=_refuse,
            raise_on_exceeded=raise_on_exceeded,
            _reserved=_reserved,
        )

    async def _reserve_daily(
        self,
        workspace_id: UUID,
        count: int,
        *,
        key_for: Callable[[UUID, date], str],
        limit_attr: str,
        headroom: str | None,
        extra_for: Callable[[Workspace, date], int] | None = None,
        redis_failed_event: str,
        refuse: Callable[[Workspace, int, int, str], Awaitable[tuple[bool, str | None]]],
        raise_on_exceeded: bool,
        _reserved: list[DailyReservation] | None,
    ) -> tuple[bool, str | None]:
        """The reserve-then-refund day counter behind
        :meth:`check_memories_per_day` and :meth:`check_turns_per_day` (#3091
        moved it here unchanged): INCRBY first, refund and refuse past the
        limit, shielded against cancellation, fail-open when Redis is down.

        ``key_for(workspace_id, day)`` builds the Redis key; ``limit_attr``
        names the ``Workspace`` property of the limit; ``extra_for(workspace,
        day)`` adds to a non-zero limit for that day (#3260: the daily limit
        resets of the memory counter; it reads nothing while they are off);
        ``headroom`` is the
        plan-headroom dimension to record (``None``: no reading);
        ``refuse(workspace, used_today, limit, resets_at)`` is the caller's
        refusal, awaited (it raises or returns ``(False, error)``).
        """
        workspace_result = await self.db.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            error = f"Workspace {workspace_id} not found"
            if raise_on_exceeded:
                raise QuotaExceededError(error)
            return False, error

        if count <= 0:
            return True, None

        limit = getattr(workspace, limit_attr)
        today = utcnow().date()
        resets_at = next_utc_midnight_iso(today)
        if extra_for is not None and limit > 0:
            limit += extra_for(workspace, today)

        async def _refuse(used_today: int) -> tuple[bool, str | None]:
            return await refuse(workspace, used_today, limit, resets_at)

        # Zero-floor (#569): 0 means the tier cannot create memories at all.
        # Nothing to reserve, so Redis is not touched.
        if limit == 0:
            return await _refuse(0)

        key = key_for(workspace_id, today)
        # Shielded (#1873): a cancellation between the INCRBY and its TTL
        # bookkeeping would leave a charge the caller never learns of.
        increment = asyncio.ensure_future(incrby_counter(key, count, ttl=_MEMORIES_PER_DAY_TTL))
        try:
            new_total = await asyncio.shield(increment)
        except asyncio.CancelledError:
            _undo_when_settled(increment, key, count)
            raise
        except RedisError as e:
            # Fail-open: never block a write because the counter is down.
            logger.warning(
                redis_failed_event,
                workspace_id=str(workspace_id),
                error=str(e),
            )
            return True, None

        # #2615: the day's count after this reservation (or after its refund)
        # for the plan headroom notice of an MCP write.
        if headroom is not None:
            record_quota_reading(
                headroom,
                QuotaReading(
                    workspace_id=workspace_id,
                    used=new_total if new_total <= limit else new_total - count,
                    limit=limit,
                    plan=workspace.plan_name,
                    resets_at=resets_at,
                ),
            )
        if new_total > limit:
            # Release the reservation so the refused attempt does not consume
            # budget. Best-effort: if this fails the phantom reservation
            # expires with the day key. In a retained, shielded task (#1873):
            # a cancellation arriving here must not strand the charge.
            refund = asyncio.ensure_future(_refund(key, count, workspace_id))
            _PENDING_UNDO.add(refund)
            refund.add_done_callback(_PENDING_UNDO.discard)
            await asyncio.shield(refund)
            return await _refuse(new_total - count)

        if _reserved is not None:
            _reserved.append(DailyReservation(key=key, count=count))
        return True, None

    async def reserve_memories_per_day(
        self, workspace_id: UUID, count: int
    ) -> DailyReservation | None:
        """``check_memories_per_day`` for a caller that may give the reservation
        back (#1873, the atomic batch).

        Returns what this call added to the counter, or None when it added
        nothing although the write may proceed (Redis unavailable — fail-open
        — or ``count <= 0``). A release must be for exactly this value: the
        day key is the one read here, so a midnight crossing or a counter
        that was down at reservation time cannot make the release lower a
        counter this call never raised.

        Raises:
            QuotaExceededError: The reservation does not fit (nothing is kept).
        """
        reserved: list[DailyReservation] = []
        await self.check_memories_per_day(
            workspace_id, count, raise_on_exceeded=True, _reserved=reserved
        )
        return reserved[0] if reserved else None

    async def release_memories_per_day(self, reservation: DailyReservation | None) -> None:
        """Give a reservation from ``reserve_memories_per_day`` back (#1873).

        For a batch that reserved up front and then wrote nothing
        (``MemoryService.remember_many`` rolled back). None — nothing was
        reserved — is a no-op. The TTL is passed in case the day key expired
        meanwhile: a key recreated by the decrement still expires. Raises
        ``RedisError`` when the counter is unreachable — the reservation then
        expires with the day key.
        """
        if reservation is None:
            return
        await incrby_counter(reservation.key, -reservation.count, ttl=_MEMORIES_PER_DAY_TTL)

    async def count_memories_created_today(
        self, workspace_id: UUID, *, today: date | None = None
    ) -> int:
        """Memories created in this workspace today (UTC), per the #1549 counter.

        Read-only GET on the day key; 0 when missing or Redis is unavailable.
        ``today`` lets a caller that also derives ``resets_at`` read the clock
        once, so a midnight crossing cannot pair one day's count with the
        next day's reset.
        """
        if today is None:
            today = utcnow().date()
        cached = await get_cache(_memories_per_day_key(workspace_id, today))
        try:
            return int(cached) if cached else 0
        except ValueError:
            return 0

    # ------------------------------------------------------------------------
    # #3091: the stored-turn day counter (key ``...:turns:{YYYY-MM-DD}``)
    # ------------------------------------------------------------------------

    async def check_turns_per_day(
        self,
        workspace_id: UUID,
        count: int = 1,
        *,
        raise_on_exceeded: bool = False,
        _reserved: list[DailyReservation] | None = None,
    ) -> tuple[bool, str | None]:
        """Reserve ``count`` stored-turn creations against today's turn quota.

        The same reserve-then-refund counter as :meth:`check_memories_per_day`
        on a key of its own, against ``Workspace.effective_turns_per_day``;
        no headroom reading. A turn write is charged here and never on the
        memory counter.

        Raises:
            QuotaExceededError: ``quota_type="turns_per_day"`` with ``limit``,
                ``used_today``, ``requested`` and ``resets_at``.
        """

        async def _refuse(
            workspace: Workspace, used_today: int, limit: int, resets_at: str
        ) -> tuple[bool, str | None]:
            error = (
                f"Daily quota for stored turns exceeded. Limit: {limit}/day, "
                f"stored today: {used_today}, requested: {count}. Resets at {resets_at}."
            )
            logger.warning(
                "turns_per_day_exceeded",
                workspace_id=str(workspace_id),
                used_today=used_today,
                requested=count,
                limit=limit,
                plan=workspace.plan_name,
            )
            if raise_on_exceeded:
                raise QuotaExceededError(
                    error,
                    **quota_gate_details(
                        workspace.plan_name,
                        "turns_per_day",
                        current=used_today,
                        limit=limit,
                        # #3111: no add-on raises it; a tier
                        # holding today's count plus the whole request.
                        required_plan=upgrade_tier_holding(
                            "turns_per_day",
                            workspace.plan_name,
                            used_today + count,
                            bonus=0,
                        ),
                        resets_at=resets_at,
                    ),
                    used_today=used_today,
                    requested=count,
                )
            return False, error

        return await self._reserve_daily(
            workspace_id,
            count,
            key_for=_turns_per_day_key,
            limit_attr="effective_turns_per_day",
            headroom=None,
            redis_failed_event="turns_per_day_redis_failed",
            refuse=_refuse,
            raise_on_exceeded=raise_on_exceeded,
            _reserved=_reserved,
        )

    async def reserve_turns_per_day(
        self, workspace_id: UUID, count: int
    ) -> DailyReservation | None:
        """:meth:`reserve_memories_per_day` for the stored-turn counter."""
        reserved: list[DailyReservation] = []
        await self.check_turns_per_day(
            workspace_id, count, raise_on_exceeded=True, _reserved=reserved
        )
        return reserved[0] if reserved else None

    async def release_turns_per_day(self, reservation: DailyReservation | None) -> None:
        """Give a reservation from :meth:`reserve_turns_per_day` back."""
        await self.release_memories_per_day(reservation)

    async def count_turns_created_today(
        self, workspace_id: UUID, *, today: date | None = None
    ) -> int:
        """Stored turns created in this workspace today (UTC); 0 when missing or
        Redis is unavailable."""
        if today is None:
            today = utcnow().date()
        cached = await get_cache(_turns_per_day_key(workspace_id, today))
        try:
            return int(cached) if cached else 0
        except ValueError:
            return 0

    # ========================================================================
    # Feature Access Checks
    # ========================================================================

    async def check_feature_access(
        self,
        workspace_id: UUID,
        feature: str,
        raise_on_denied: bool = False,
    ) -> tuple[bool, str | None]:
        """Check if workspace's plan includes a feature.

        Args:
            workspace_id: Workspace ID
            feature: Feature name (e.g., 'reranking', 'oauth', 'team_invitations')
            raise_on_denied: If True, raise FeatureNotAvailableError

        Returns:
            Tuple of (has_access, error_message)

        Raises:
            FeatureNotAvailableError: If raise_on_denied=True and feature not available
        """
        # Get workspace
        workspace_result = await self.db.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            error = f"Workspace {workspace_id} not found"
            if raise_on_denied:
                raise FeatureNotAvailableError(error)
            return False, error

        # Check if plan includes feature
        if not has_feature(workspace.plan_name, feature):
            # Get required plan tier
            from config.plan_tiers import get_required_plan_for_feature

            try:
                required_plan = get_required_plan_for_feature(feature)
            except ValueError:
                required_plan = "unknown"

            # Shared with the create gates that already hold the workspace
            # row (#1551) so every refusal derives the tier the same way.
            error = feature_denied_message(workspace.plan_name, feature)
            logger.info(
                "feature_access_denied",
                workspace_id=str(workspace_id),
                feature=feature,
                plan=workspace.plan_name,
                required_plan=required_plan,
            )

            if raise_on_denied:
                raise FeatureNotAvailableError.for_feature(workspace.plan_name, feature)
            return False, error

        return True, None

    # ========================================================================
    # Multi-workspace Restrictions
    # ========================================================================

    async def check_workspace_creation_allowed(
        self,
        user_id: str,
        raise_on_denied: bool = False,
    ) -> tuple[bool, str | None]:
        """Check if user can create another workspace.

        Issue #276 (updated by Issue #661, refined by #674/#675, #1550):
        the owned-workspace cap is ``1 (base) + users.workspace_slot_bonus
        + owned_workspace_grant`` of the highest tier the user owns
        (free 0 / basic 0 / pro 2 / promax 19). Block-new-only: a user
        above the cap (e.g. after downgrading that workspace) keeps every
        workspace — only creating another is refused here. Joined
        workspaces (via invite) do not count toward this limit — they
        consume the inviting workspace's seat quota, which the inviter
        pays for.

        Issue #677 (sub-C): a per-user ``pg_advisory_xact_lock`` is
        acquired before the count/cap read to close the TOCTOU race
        where two concurrent create paths could each observe
        ``count < cap`` and both insert. The lock is xact-scoped, so
        the caller must wrap the cap check and the workspace insert in
        the same transaction for the serialization to extend across
        the insert.

        Rollout (Issue #661, refined by #677): when
        ``settings.enforce_workspace_cap`` is False (default), the
        method logs over-cap creates but still returns OK so affected
        accounts surface via telemetry. Lock-acquire failures
        (``lock_timeout`` or unexpected DB errors) follow a hybrid fail
        policy: deny when ``enforce=True`` (cap is the safety
        invariant), allow + log when ``enforce=False`` (log-only mode
        must not generate false denials).

        Args:
            user_id: User ID
            raise_on_denied: If True, raise QuotaExceededError

        Returns:
            Tuple of (can_create, error_message)

        Raises:
            QuotaExceededError: If raise_on_denied=True, the limit is
                reached, AND ``settings.enforce_workspace_cap`` is True.
        """
        from config.settings import get_settings
        from utils.plan_resolver import (
            cap_on_tier,
            get_user_workspace_cap_summary,
            next_tier_with_more_workspaces,
        )

        settings = get_settings()

        # Issue #677 (sub-C): acquire a per-user advisory lock so the
        # subsequent count/cap read and the caller's workspace insert
        # serialize per user_id. On lock_timeout / DB error the
        # transaction is in error state and MUST be rolled back before
        # any further statement — Postgres rejects everything until then.
        # Hybrid fail policy: deny when enforced (cap is the safety
        # invariant), allow when not enforced (log-only must not
        # produce false denials).
        lock_wait_ms: float | None = None
        try:
            lock_wait_ms = await self._acquire_workspace_create_lock(user_id)
        except DBAPIError as exc:
            # Catch the broader SQLAlchemy DBAPI wrapper so we cover every
            # driver mapping for SQLSTATE 55P03 — asyncpg has historically
            # mapped lock-cancellation to several exception subclasses, so
            # narrowing to OperationalError would let real lock_timeouts
            # bypass this branch (PR #686 Copilot review). asyncpg surfaces
            # the SQLSTATE as ``sqlstate``; psycopg2 as ``pgcode``.
            sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
            reason = "lock_timeout" if sqlstate == "55P03" else "lock_error"
            logger.warning(
                "workspace_create_lock_failed",
                user_id=user_id,
                reason=reason,
                sqlstate=sqlstate,
                enforced=settings.enforce_workspace_cap,
            )
            # The session is poisoned until rollback — issue it before
            # we either deny or fall back to allow.
            await self.db.rollback()
            if settings.enforce_workspace_cap:
                error = "Workspace creation temporarily unavailable. Please retry in a moment."
                if raise_on_denied:
                    raise QuotaExceededError(error) from exc
                return False, error
            # enforce=False: log-only mode must not generate false
            # denials on infrastructure errors — allow the create.
            return True, None

        # Issue #675 (epic #674 sub-A) / #1550: cap = 1 (base) +
        # users.workspace_slot_bonus + owned_workspace_grant of the highest
        # tier the user owns. The plan_resolver helper resolves everything
        # in a single SELECT (JOIN of users + workspaces) so the gate and
        # the dashboard read consistent state.
        summary = await get_user_workspace_cap_summary(self.db, user_id)
        workspace_count, cap = summary.owned_count, summary.cap

        if workspace_count >= cap:
            # #1550 upsell-ready refusal: name the tier the cap derives from
            # and the next tier that grants more slots (None on the top tier,
            # in which case the upgrade sentence is dropped).
            next_tier = next_tier_with_more_workspaces(summary.tier)
            upsell = ""
            if next_tier is not None:
                next_display = get_plan_tier(next_tier).display_name
                next_cap = cap_on_tier(summary, next_tier)
                upsell = f"Upgrade to {next_display} to own up to {next_cap}. "
            error = (
                f"Workspace limit reached. "
                f"You currently own {workspace_count} workspace(s) "
                f"(cap: {cap} on the {get_plan_tier(summary.tier).display_name} plan). "
                f"{upsell}You can still join other workspaces as a member via invite."
            )
            logger.warning(
                "workspace_creation_denied",
                user_id=user_id,
                current_owned_workspaces=workspace_count,
                max_owned_workspaces=cap,
                tier=summary.tier,
                tier_grant=summary.tier_grant,
                enforced=settings.enforce_workspace_cap,
                lock_wait_ms=lock_wait_ms,
                reason="over_cap",
            )

            # Issue #661 rollout gate: when the flag is off, log but allow.
            if not settings.enforce_workspace_cap:
                return True, None

            if raise_on_denied:
                # Issue #680: carry structured fields in ``details`` so clients
                # (e.g. WorkspaceCreateForm) can localize the message instead of
                # surfacing the English string verbatim. ``quota_type`` is the
                # discriminator the frontend keys off (``error`` stays the shared
                # ``QUOTA-001``); ``owned_count`` / ``cap`` feed the i18n
                # placeholders. Future quota types follow the same convention.
                # #1550: ``tier`` / ``next_tier`` are plan KEYS (not display
                # names) so the client can localize the upsell itself.
                raise QuotaExceededError(
                    error,
                    **quota_gate_details(
                        summary.tier,
                        "workspace_limit_reached",
                        current=workspace_count,
                        limit=cap,
                        # The next tier that grants more slots is already
                        # resolved for the message; it IS the upgrade path.
                        required_plan=next_tier,
                    ),
                    # #1644: ``owned_count`` / ``cap`` are the legacy names of
                    # ``current`` / ``limit`` and are kept verbatim — an older
                    # client (WorkspaceCreateForm) reads them.
                    owned_count=workspace_count,
                    cap=cap,
                    tier=summary.tier,
                    next_tier=next_tier,
                )
            return False, error

        # Info-level success log so the 7-day observation window can
        # measure lock_wait_ms p99 across normal (under-cap) creates,
        # not just denials — without this, contention is invisible
        # until users hit the cap (PR #686 loop 4 review).
        logger.info(
            "workspace_create_gate_passed",
            user_id=user_id,
            current_owned_workspaces=workspace_count,
            max_owned_workspaces=cap,
            tier=summary.tier,
            tier_grant=summary.tier_grant,
            lock_wait_ms=lock_wait_ms,
            enforced=settings.enforce_workspace_cap,
        )
        return True, None

    async def _acquire_workspace_create_lock(self, user_id: str) -> float:
        """Acquire a per-user advisory lock for workspace-creation cap gating.

        Issue #677 (sub-C): serializes concurrent create paths for the
        same user so the cap check and the caller's insert behave as
        one critical section. The lock is xact-scoped — Postgres releases
        it on commit/rollback, so the calling transaction must hold both
        the cap check and the insert for the lock to fully serialize the
        read-then-write.

        ``SET LOCAL lock_timeout = '5s'`` keeps a pathologically long
        peer transaction from stalling our worker indefinitely. On
        timeout Postgres raises SQLSTATE 55P03 (``lock_not_available``);
        the caller maps that to fail-closed vs fail-open via
        ``settings.enforce_workspace_cap``.

        ``hashtextextended(:key, 0)`` returns a 64-bit hash matching
        the bigint signature of single-key ``pg_advisory_xact_lock``.
        At 64 bits the birthday-paradox collision probability is
        negligible (~2^32 users for 50%) — vs ``hashtext`` which is
        32-bit and would collide at ~65k users, potentially causing
        unrelated users to block each other under load (PR #686
        loop 4 review).

        Coverage note: this helper only serializes callers of
        ``check_workspace_creation_allowed``. The auto-create paths
        ``WorkspaceService.ensure_personal_workspace`` and
        ``ContextService._ensure_personal_workspace`` insert personal
        workspaces directly without going through this gate. Closing
        the cap on those paths is tracked separately (out of scope
        for #677, which is the user-initiated ``POST /workspaces``
        gate).

        Args:
            user_id: User ID (OAuth ``sub`` claim).

        Returns:
            Elapsed wait time in milliseconds (float — sub-millisecond
            precision matters when distinguishing "fast path, no
            contention" from "lock granted immediately after queue
            drain"). Measurement scope is the advisory-lock acquire
            statement only — the preceding ``SET LOCAL`` round-trip is
            excluded, so the value reflects time spent waiting for the
            lock plus the single SELECT round-trip (typically <2 ms
            without contention).
        """
        from services.workspace_locks import owner_lock_key

        lock_key = owner_lock_key(user_id)

        # SET LOCAL applies to the rest of the current transaction, not
        # just to the immediately-following statement. The caller's
        # transaction continues past this helper into the workspace
        # INSERT (and any other statements WorkspaceService.create_workspace
        # issues), which must NOT inherit a 5s lock_timeout — without the
        # reset below they would unexpectedly time out on any lock wait
        # (PR #686 Copilot review). The acquire is bracketed by SET to
        # 5s on entry and reset to '0' (no timeout, session default) on
        # exit so the remainder of the caller's transaction is unaffected.
        await self.db.execute(text("SET LOCAL lock_timeout = '5s'"))

        start = time.monotonic()
        acquired = False
        try:
            await self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))").bindparams(
                    key=lock_key
                )
            )
            acquired = True
        finally:
            elapsed_ms = (time.monotonic() - start) * 1000

        # Reset is OUTSIDE the try/finally: we only run it on success, and
        # we let any reset error bubble up so the caller sees the poisoned
        # session and applies the lock-error policy (PR #686 loop 3 review).
        # When ``acquired`` is False, the tx is in error state from the
        # acquire failure — the caller's except branch will rollback and
        # clear the lock_timeout setting along with it.
        if acquired:
            await self.db.execute(text("SET LOCAL lock_timeout = '0'"))
        return elapsed_ms

    async def check_context_creation_allowed(
        self,
        workspace_id: UUID,
        raise_on_denied: bool = False,
    ) -> tuple[bool, str | None]:
        """Check if workspace can create another context.

        Free plan: Max 1 context/workspace
        Basic/Pro: Unlimited contexts

        Args:
            workspace_id: Workspace ID
            raise_on_denied: If True, raise QuotaExceededError

        Returns:
            Tuple of (can_create, error_message)

        Raises:
            QuotaExceededError: If raise_on_denied=True and limit reached
        """
        # Get workspace
        workspace_result = await self.db.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            error = f"Workspace {workspace_id} not found"
            if raise_on_denied:
                raise QuotaExceededError(error)
            return False, error

        # Get effective limit (plan base + addon bonus).
        #
        # Go through the model property rather than adding the two numbers here
        # (#1487): `effective_max_contexts` applies `_zero_floor`, so a tier
        # whose base is 0 cannot be lifted by an addon. This was the only
        # context-cap site doing raw addition, which meant the number enforced on
        # create could disagree with the number every other site — and now the
        # API response — reports.
        plan = get_plan_tier(workspace.plan_name)
        max_contexts = workspace.effective_max_contexts

        # Count current contexts
        context_count_result = await self.db.execute(
            select(func.count(Context.id)).where(
                Context.workspace_id == workspace_id,
                Context.deleted_at.is_(None),
            )
        )
        context_count = context_count_result.scalar() or 0

        # Check against limit
        if context_count >= max_contexts:
            # #1644: the upgrade tier comes from the registry, not a literal.
            # "Upgrade to Basic or Pro plan" sat one line under an
            # interpolated ``plan.display_name``, so under a display-name
            # override the same sentence named the same tier two ways. The
            # sentence is DROPPED entirely when no tier raises the cap, so the
            # message never promises an upgrade that does not exist.
            upgrade = _context_cap_upgrade_tier(workspace, context_count + 1)
            error = (
                f"Context limit reached. "
                f"Your {plan.display_name} plan allows {max_contexts} context(s) per workspace."
            ) + (
                f" Upgrade to {PLAN_TIERS[upgrade].display_name} plan for more contexts."
                if upgrade
                else ""
            )
            logger.warning(
                "context_creation_denied",
                workspace_id=str(workspace_id),
                current_contexts=context_count,
                max_contexts=max_contexts,
                plan=workspace.plan_name,
            )

            if raise_on_denied:
                # #1644 S3: this cap used to be the one quota refusal with no
                # ``quota_type`` and no counts at all.
                raise QuotaExceededError(
                    error,
                    **quota_gate_details(
                        workspace.plan_name,
                        "contexts",
                        current=context_count,
                        limit=max_contexts,
                        required_plan=upgrade,
                    ),
                )
            return False, error

        return True, None

    # ========================================================================
    # Member Quota Checks (Issue #229)
    # ========================================================================

    async def check_member_quota(
        self,
        workspace_id: UUID,
        raise_on_exceeded: bool = False,
        *,
        exclude_invitation_id: int | None = None,
    ) -> tuple[bool, str | None]:
        """Check if workspace can invite more members.

        Counts both current members and pending (non-expired) invitations
        to prevent over-inviting.

        Args:
            workspace_id: Workspace ID
            raise_on_exceeded: If True, raise QuotaExceededError
            exclude_invitation_id: The pending invitation being accepted. It is
                left out of the pending count: accepting it turns the seat it
                reserved into the member's seat instead of taking a second one
                (#2564).

        Returns:
            Tuple of (can_invite, error_message)

        Raises:
            QuotaExceededError: If raise_on_exceeded=True and quota exceeded

        Issue #229: Implement team member limit (10 members max for Pro plan)
        """
        # Get workspace
        workspace_result = await self.db.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            error = f"Workspace {workspace_id} not found"
            if raise_on_exceeded:
                raise QuotaExceededError(error)
            return False, error

        # Count current members
        member_count_result = await self.db.execute(
            select(func.count(WorkspaceMember.id)).where(
                WorkspaceMember.workspace_id == workspace_id
            )
        )
        member_count = member_count_result.scalar() or 0

        # Count pending invitations (not accepted, not expired)
        pending_stmt = select(func.count(WorkspaceInvitation.id)).where(
            WorkspaceInvitation.workspace_id == workspace_id,
            WorkspaceInvitation.accepted_at.is_(None),
            or_(
                WorkspaceInvitation.expires_at.is_(None),
                WorkspaceInvitation.expires_at > utcnow(),
            ),
        )
        if exclude_invitation_id is not None:
            pending_stmt = pending_stmt.where(WorkspaceInvitation.id != exclude_invitation_id)
        pending_count_result = await self.db.execute(pending_stmt)
        pending_count = pending_count_result.scalar() or 0

        total_used = member_count + pending_count

        # Check limit using EffectiveQuotaService to avoid drift
        from services.effective_quota_service import EffectiveQuotaService

        effective = await EffectiveQuotaService(self.db).get_effective_quotas(workspace_id)
        max_members = effective["max_members"]
        if total_used >= max_members:
            error = (
                f"Member limit reached ({max_members} seats). "
                f"Current members: {member_count}, Pending invitations: {pending_count}. "
                f"Upgrade your plan or add member slots to invite more."
            )
            logger.warning(
                "member_quota_exceeded",
                workspace_id=str(workspace_id),
                member_count=member_count,
                pending_count=pending_count,
                total_used=total_used,
                limit=max_members,
                plan=workspace.plan_name,
            )

            if raise_on_exceeded:
                raise QuotaExceededError(
                    error,
                    **quota_gate_details(
                        workspace.plan_name,
                        "members",
                        current=total_used,
                        limit=max_members,
                        # #3111: one more seat, with the kept add-on.
                        required_plan=upgrade_tier_holding(
                            "max_members_per_workspace",
                            workspace.plan_name,
                            total_used + 1,
                            bonus=workspace.addon_member_bonus,
                        ),
                        feature="team_invitations",
                    ),
                )
            return False, error

        return True, None

    # ========================================================================
    # MCP Rate Limit (Issue #149)
    # ========================================================================

    async def count_mcp_calls_today(self, workspace_id: UUID) -> int:
        """Count today's MCP tool calls for a workspace.

        Lightweight helper — only runs the COUNT query without fetching workspace.
        Used by get_usage to avoid redundant workspace lookup.

        Args:
            workspace_id: Workspace ID

        Returns:
            Number of MCP calls today
        """
        today = utcnow().date()
        count_result = await self.db.execute(
            select(func.count(UsageStats.id)).where(
                UsageStats.workspace_id == workspace_id,
                UsageStats.date == today,
                UsageStats.method == "MCP",
            )
        )
        return count_result.scalar() or 0

    async def check_mcp_rate_limit(
        self,
        workspace_id: UUID,
    ) -> tuple[bool, int, int]:
        """Check if workspace has remaining MCP calls for today.

        Counts today's MCP tool calls from usage_stats and compares
        against effective_mcp_calls_per_day quota.

        Uses existing idx_usage_stats_workspace_date index.

        Args:
            workspace_id: Workspace ID

        Returns:
            Tuple of (allowed, used_today, daily_limit).
            allowed=False when used_today >= daily_limit.

        Raises:
            ValueError: If workspace not found
        """
        # Fetch workspace first to short-circuit on missing workspace before COUNT
        workspace_result = await self.db.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            raise ValueError(f"Workspace {workspace_id} not found")

        today = utcnow().date()

        count_result = await self.db.execute(
            select(func.count(UsageStats.id)).where(
                UsageStats.workspace_id == workspace_id,
                UsageStats.date == today,
                UsageStats.method == "MCP",
            )
        )
        used_today = count_result.scalar() or 0

        daily_limit = workspace.effective_mcp_calls_per_day

        if used_today >= daily_limit:
            logger.warning(
                "mcp_rate_limit_exceeded",
                workspace_id=str(workspace_id),
                used_today=used_today,
                daily_limit=daily_limit,
                plan=workspace.plan_name,
            )
            return False, used_today, daily_limit

        return True, used_today, daily_limit

    # ========================================================================
    # Quota Status
    # ========================================================================

    async def get_quota_status(self, workspace_id: UUID) -> dict[str, Any]:
        """Get comprehensive quota status for workspace.

        Returns current usage, limits, and warning flags.

        Args:
            workspace_id: Workspace ID

        Returns:
            Dict with quota status:
                - memory: {current, limit, percentage, warning, exceeded}
                - memories_today: {current, limit, percentage, warning, exceeded,
                  resets_at} (#1549 daily memory-creation quota)
                - turn_memory, turns_today: the same two shapes for the
                  stored-turn pool (#3091)
                - features: {reranking, oauth} (bool)
        """
        # Get workspace
        workspace_result = await self.db.execute(
            select(Workspace).where(Workspace.id == workspace_id)
        )
        workspace = workspace_result.scalar_one_or_none()

        if not workspace:
            return {}

        # Get plan tier
        plan = get_plan_tier(workspace.plan_name)

        # Memory usage: the workspace-scoped live count (#1946).
        memory_count = await count_live_memories(self.db, workspace_id)

        # Calculate percentages
        effective_limit = workspace.effective_memory_limit
        memory_percentage = (memory_count / effective_limit * 100) if effective_limit > 0 else 0

        # Issue #1549: today's memory creations vs the daily quota (Redis read).
        # One clock read for both the counter key and resets_at.
        today = utcnow().date()
        created_today = await self.count_memories_created_today(workspace_id, today=today)
        daily_limit = workspace.effective_memories_per_day
        daily_percentage = (created_today / daily_limit * 100) if daily_limit > 0 else 0

        # #3091: the stored-turn pool, shaped like the two blocks above.
        turn_count = await count_live_turns(self.db, workspace_id)
        turn_limit = workspace.effective_turn_memory_limit
        turn_percentage = (turn_count / turn_limit * 100) if turn_limit > 0 else 0
        turns_today = await self.count_turns_created_today(workspace_id, today=today)
        turns_daily_limit = workspace.effective_turns_per_day
        turns_daily_percentage = (
            (turns_today / turns_daily_limit * 100) if turns_daily_limit > 0 else 0
        )

        return {
            "memory": {
                "current": memory_count,
                "limit": effective_limit,
                "percentage": round(memory_percentage, 2),
                "warning": memory_percentage >= 80,
                "exceeded": memory_percentage >= 100,
            },
            "memories_today": {
                "current": created_today,
                "limit": daily_limit,
                "percentage": round(daily_percentage, 2),
                "warning": daily_percentage >= 80,
                "exceeded": daily_percentage >= 100,
                "resets_at": next_utc_midnight_iso(today),
            },
            "turn_memory": {
                "current": turn_count,
                "limit": turn_limit,
                "percentage": round(turn_percentage, 2),
                "warning": turn_percentage >= 80,
                "exceeded": turn_percentage >= 100,
            },
            "turns_today": {
                "current": turns_today,
                "limit": turns_daily_limit,
                "percentage": round(turns_daily_percentage, 2),
                "warning": turns_daily_percentage >= 80,
                "exceeded": turns_daily_percentage >= 100,
                "resets_at": next_utc_midnight_iso(today),
            },
            "features": {
                "reranking": "reranking" in plan.features,
                "oauth": "oauth" in plan.features,
            },
            "plan": {
                "name": workspace.plan_name,
                "display_name": plan.display_name,
            },
        }
