"""Per-workspace file-storage quota — Redis-backed reservation (Issue #485).

Issue #332 lesson: REST and MCP paths MUST share the same quota check.
This module is the canonical shared service that ``FileStorageService``
funnels both routes through. The CI grep gate (Commit 7+) verifies no
handler calls these functions outside the service layer.

Key format: ``storage:bytes:{workspace_id}``

- Workspace-scoped (storage is workspace-level, not context-level).
- **No TTL** — storage is a hard cap, not a rate limit. The counter is
  durable; reseed from DB on key miss (cold-start / Redis flush).
- ``release_storage_bytes`` reverses a reservation when an upload
  fails (orphan sweeper) or a file is soft-deleted (R5: immediate
  quota release in same txn).
- Fail-open on ``RedisError`` (matches ``resource_quota_service`` —
  Redis outage MUST NOT block uploads; reconcile via DB sweep later).
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from db.redis import get_cache, get_redis_client, incrby_counter, set_cache
from utils.exceptions import QuotaExceededError, RedisError
from utils.logger import get_logger

logger = get_logger(__name__)

# Module-level cache of the registered Lua script, keyed by the
# ``id()`` of the Redis client it was registered against. ``register_script``
# allocates a ``Script`` wrapper and computes the SHA1 on each call, so
# caching at first use avoids per-reservation overhead on the upload
# hot path (Phase 6 review note + Copilot loop 2 finding). Auto-invalidates
# when ``db.redis`` replaces its client: after ``close_redis()`` (worker
# shutdown, tests) or when a test runs on a new event loop (#1995).
# ``id(client)`` differs, so the next call re-registers against the new
# client; the cached ``Script`` keeps the old client alive until then, so
# its ``id`` cannot be reused. In production a worker builds one client.
_reserve_quota_script: tuple[int, Any] | None = None

# Sentinel returned by the atomic reserve Lua script when the requested
# reservation would push past the quota ceiling. Any non-negative integer
# returned by the script is the post-INCRBY total.
_CAP_EXCEEDED = -1

# Atomic GET → cap check → INCRBY for storage quota (Issue #554).
#
# The pre-#554 implementation did the three steps as separate Redis
# round-trips, leaving a TOCTOU window where two concurrent reservations
# could both pass the cap check before either INCRBY landed —
# over-committing by up to one ``size_bytes`` per racing pair.
#
# Inline string per the existing convention in
# ``tasks/neural_calibration.py``; this codebase has no ``lua/`` directory.
#
# KEYS[1]: quota counter key (``storage:bytes:{workspace_id}``)
# ARGV[1]: size_bytes to reserve (positive integer)
# ARGV[2]: quota_bytes ceiling (positive integer)
# Returns: ``{result, current}`` array. ``result`` is the post-INCRBY
# total on success, or ``-1`` if the cap would be exceeded. ``current``
# is the value the Lua GET observed inside the atomic window, used for
# accurate operator-facing error messages (the seed-time value that
# Python computes outside the atomic window can be stale by the time
# the EVAL fires under concurrent load).
_RESERVE_QUOTA_SCRIPT = (
    "local current = tonumber(redis.call('get', KEYS[1])) or 0 "
    "local size = tonumber(ARGV[1]) "
    "local quota = tonumber(ARGV[2]) "
    "if current + size > quota then return {-1, current} end "
    "return {redis.call('incrby', KEYS[1], size), current}"
)


def _build_key(workspace_id: UUID) -> str:
    return f"storage:bytes:{workspace_id}"


async def _atomic_check_and_incr(
    key: str,
    size_bytes: int,
    quota_bytes: int,
) -> tuple[int, int]:
    """Run the atomic check-then-INCRBY Lua script.

    Returns ``(result, current_at_lua)`` where ``result`` is the
    post-INCRBY total on success or :data:`_CAP_EXCEEDED` when the
    reservation would exceed ``quota_bytes``, and ``current_at_lua``
    is the value the Lua GET observed inside the atomic window
    (use this for accurate operator-facing error messages — the
    seed-time value computed outside the atomic window may be stale
    by the time the EVAL fires under concurrent load). Any error
    from the underlying Redis client (network, server, or
    script-execution failure, including a malformed result that
    breaks ``int()``) is wrapped as :class:`RedisError` so the outer
    fail-open clause in :func:`reserve_storage_bytes` catches it via
    the existing ``except RedisError`` branch.
    """
    global _reserve_quota_script
    client = get_redis_client()
    client_id = id(client)
    if _reserve_quota_script is None or _reserve_quota_script[0] != client_id:
        _reserve_quota_script = (client_id, client.register_script(_RESERVE_QUOTA_SCRIPT))
    script = _reserve_quota_script[1]
    try:
        result = await script(keys=[key], args=[size_bytes, quota_bytes])
        return (int(result[0]), int(result[1]))
    except asyncio.CancelledError:
        # Re-raise so graceful task cancellation (deploys, shutdown,
        # request abort) is honored. Wrapping CancelledError as
        # RedisError would let the outer fail-open clause swallow it
        # and break cooperative cancellation.
        raise
    except Exception as exc:
        # Catching ``Exception`` is broad on purpose: ``ValueError``
        # from ``int(None)`` (if the script ever returns nil) and
        # ``IndexError`` from a malformed array must also flow
        # through fail-open rather than bubble as a 500. Wrap as
        # project ``RedisError`` to match the ``db/redis.py``
        # helpers' discipline.
        raise RedisError(f"Failed to run quota reserve script: {exc}") from exc


async def reserve_storage_bytes(
    workspace_id: UUID,
    size_bytes: int,
    quota_bytes: int,
    db: AsyncSession,
) -> None:
    """Atomically reserve ``size_bytes`` against ``quota_bytes`` ceiling.

    Reseeds from DB on Redis key miss — matches the durable-counter
    semantics of file storage (vs the ephemeral hour-window of
    ``resource_quota_service``).

    Args:
        workspace_id: Owning workspace.
        size_bytes: Bytes to reserve. Caller passes the upload size from
            ``upload-init``. Must be > 0.
        quota_bytes: Maximum allowed bytes. ``Workspace.effective_storage_limit_bytes``.
            ``0`` means the plan has no file storage (the zero-floor rule of
            every quota, #569 / #3112): every reservation is refused, before
            the Redis counter is read or seeded.
        db: Async session, used for DB reseed on Redis cache miss (and for
            the stored-bytes figure of a refusal at ``quota_bytes == 0``).

    Raises:
        QuotaExceededError: Reserving ``size_bytes`` would push past
            ``quota_bytes`` (always, when ``quota_bytes`` is 0).
        ValueError: ``size_bytes <= 0`` or ``quota_bytes < 0`` (defensive;
            negative plan limits are refused at startup).

    Fail-open: ``RedisError`` is logged and swallowed so uploads are
    not blocked. The next Redis-healthy reservation reseeds from DB.

    The cap check + INCRBY run inside a single Redis Lua EVAL (Issue
    #554), closing the TOCTOU window present in the pre-#554
    GET → check → INCRBY sequence.
    """
    if size_bytes <= 0:
        msg = f"size_bytes must be > 0, got {size_bytes}"
        raise ValueError(msg)
    if quota_bytes < 0:
        msg = f"quota_bytes must be >= 0, got {quota_bytes}"
        raise ValueError(msg)
    if quota_bytes == 0:
        # #3112: no file storage on this plan. Refused before the counter is
        # read or seeded; the stored figure comes from the rows.
        current = await _aggregate_from_db(workspace_id, db)
        logger.warning(
            "storage_quota_exceeded",
            workspace_id=str(workspace_id),
            current_bytes=current,
            quota_bytes=0,
            requested_bytes=size_bytes,
        )
        raise QuotaExceededError(
            message=f"Storage quota exceeded: {current + size_bytes} / 0 bytes",
            quota_type="storage_bytes",
            limit=0,
            current=current,
            requested=size_bytes,
        )

    key = _build_key(workspace_id)

    try:
        # Step 1: ensure the counter is seeded so the Lua GET sees a
        # value rather than nil. The seed-on-miss reseed window is
        # documented as racy in ``_get_or_seed_counter``; that posture
        # is preserved (the Lua refactor only closes the TOCTOU between
        # steps 1 and 2 — it does not add a seed-time lock).
        await _get_or_seed_counter(workspace_id, db, key)

        # Step 2: atomic GET → cap check → INCRBY. ``current_at_lua``
        # is the value the Lua's own GET observed inside the atomic
        # window — accurate for operator-facing error messages even
        # under concurrent reservations landing between steps 1 and 2.
        new_total, current_at_lua = await _atomic_check_and_incr(key, size_bytes, quota_bytes)

        if new_total == _CAP_EXCEEDED:
            logger.warning(
                "storage_quota_exceeded",
                workspace_id=str(workspace_id),
                current_bytes=current_at_lua,
                quota_bytes=quota_bytes,
                requested_bytes=size_bytes,
            )
            raise QuotaExceededError(
                message=(
                    f"Storage quota exceeded: {current_at_lua + size_bytes} / {quota_bytes} bytes"
                ),
                quota_type="storage_bytes",
                limit=quota_bytes,
                current=current_at_lua,
                requested=size_bytes,
            )

        logger.debug(
            "storage_quota_reserved",
            workspace_id=str(workspace_id),
            previous_bytes=current_at_lua,
            reserved_bytes=size_bytes,
            new_total=new_total,
            quota_bytes=quota_bytes,
        )
    except QuotaExceededError:
        raise
    except RedisError as exc:
        logger.error("storage_quota_redis_failed", workspace_id=str(workspace_id), error=str(exc))
        return


async def bump_committed_storage_bytes(
    workspace_id: UUID,
    size_bytes: int,
) -> None:
    """Increment the workspace's Redis counter without a quota check.

    Used by ``FileStorageService.migrate_attachment`` to keep the live
    counter in sync after committing a migrated row directly into
    ``status='uploaded'``. Unlike ``reserve_storage_bytes`` this does
    not check or raise on cap exceedance — migrations restore data
    that already exists; the cap was implicitly satisfied at original
    upload time.

    Fail-open on RedisError — next reseed self-corrects from DB.
    """
    if size_bytes <= 0:
        return
    key = _build_key(workspace_id)
    try:
        await incrby_counter(key, size_bytes)
    except RedisError as exc:
        logger.warning(
            "storage_quota_bump_redis_failed",
            workspace_id=str(workspace_id),
            error=str(exc),
        )


async def release_storage_bytes(
    workspace_id: UUID,
    size_bytes: int,
) -> None:
    """Reverse a previous reservation by ``size_bytes``.

    Called by:

    - Orphan sweeper when ``status='reserved'`` rows expire (R3).
    - ``FileStorageService.delete_file`` immediately on soft-delete (R5).
    - ``FileStorageService.confirm_upload`` if ``head_object`` reports a
      smaller-than-reserved size (truncation refund).

    Idempotency: a second release for the same bytes will floor the
    counter at zero on next reseed; we don't try to detect double-release
    here. Net effect is "slightly under-counted in Redis until next
    reseed", which is the safer drift direction.

    Fail-open on Redis errors — sweeper retries naturally on next tick.
    """
    if size_bytes <= 0:
        return

    key = _build_key(workspace_id)
    try:
        new_total = await incrby_counter(key, -size_bytes)
        # Floor at zero — INCRBY with a negative can go below 0 if we
        # released more than was reserved. Reseed-on-miss handles
        # eventual consistency; here we just log so tests can see it.
        if new_total < 0:
            logger.warning(
                "storage_quota_release_underflow",
                workspace_id=str(workspace_id),
                released_bytes=size_bytes,
                new_total=new_total,
            )
        else:
            logger.debug(
                "storage_quota_released",
                workspace_id=str(workspace_id),
                released_bytes=size_bytes,
                new_total=new_total,
            )
    except RedisError as exc:
        # Redis is down at release time — we cannot DECRBY now and the
        # caller will continue without retry (release is post-commit
        # in delete_file / sweeper / truncation refund, all best-effort).
        # Without further action the counter would remain
        # over-counted until either the 24h reseed TTL expires OR an
        # operator manually drops the key. Both are slow.
        #
        # Mitigation: best-effort EXPIRE the key to a short TTL so the
        # next access reseeds from the DB aggregate (which is the
        # source of truth — committed bytes are durable). If even
        # that EXPIRE call fails, log loudly so ops can intervene
        # (Copilot loop 5 finding on PR #551).
        logger.error(
            "storage_quota_release_redis_failed",
            workspace_id=str(workspace_id),
            error=str(exc),
        )
        try:
            from db.redis import get_redis_client

            client = get_redis_client()
            # 60s TTL so the next reservation reseeds from DB instead of
            # carrying the stale over-counted value forward. Reseeding
            # is the existing recovery path; this just triggers it.
            await client.expire(_build_key(workspace_id), 60)
            logger.info(
                "storage_quota_release_forced_reseed",
                workspace_id=str(workspace_id),
                expire_ttl_seconds=60,
            )
        except Exception as expire_exc:  # noqa: BLE001 — last-resort
            logger.error(
                "storage_quota_release_force_reseed_failed",
                workspace_id=str(workspace_id),
                error=str(expire_exc),
            )


async def expire_erased_attachment_quota(workspace_id: UUID) -> None:
    """Schedule the usual DB reseed without replaying a decrement on worker retries.

    Keep concurrent reservations intact. LT also sets an expiry on an
    unbounded counter, but never extends an already scheduled reseed.
    The caller keeps its durable outbox marker when Redis is unavailable.
    """
    await get_redis_client().expire(_build_key(workspace_id), 60, lt=True)


async def reseed_storage_counter(workspace_id: UUID, db: AsyncSession) -> int | None:
    """Rewrite the Redis counter from the database aggregate, with the seed TTL.

    For writes that change what the counter should hold without going
    through a reservation (the #1966 backfill). Neither a decrement nor a
    delete is safe there: a decrement creates a negative key with no TTL
    when none exists and subtracts bytes a reseed already left out; a
    delete races the reservation Lua (``GET`` → nil → ``INCRBY``, no
    ``EXPIRE``), which would leave a TTL-less key holding one reservation's
    delta instead of the aggregate. ``SET`` with the 24h TTL can at worst
    lose one in-flight increment, never the aggregate, and the next TTL
    expiry reseeds anyway. Fail-open on Redis errors: the stale value keeps
    its TTL and is logged.

    Returns:
        The value written, or ``None`` when Redis refused it.
    """
    key = _build_key(workspace_id)
    seeded = await _aggregate_from_db(workspace_id, db)
    try:
        await set_cache(key, str(seeded), ttl=86400)
    except RedisError as exc:
        logger.error(
            "storage_quota_counter_reseed_failed",
            workspace_id=str(workspace_id),
            seeded_bytes=seeded,
            error=str(exc),
        )
        return None
    logger.info(
        "storage_quota_counter_reseeded", workspace_id=str(workspace_id), seeded_bytes=seeded
    )
    return seeded


async def get_current_storage_usage(
    workspace_id: UUID,
    db: AsyncSession,
) -> int:
    """Return current Redis counter, reseeding from DB on miss.

    Used by dashboards / admin pages to display "X / Y MB used".
    """
    key = _build_key(workspace_id)
    try:
        return await _get_or_seed_counter(workspace_id, db, key)
    except RedisError:
        # Fall back to a fresh DB aggregate — slow but correct.
        return await _aggregate_from_db(workspace_id, db)


async def _get_or_seed_counter(
    workspace_id: UUID,
    db: AsyncSession,
    key: str,
) -> int:
    """Read Redis counter, reseed from DB if missing.

    The reseed window is racy — two concurrent reservations both miss
    the key, both run the DB aggregate, both ``set_cache`` (last writer
    wins). Net effect is at worst one reservation skipped against the
    cap (the under-counted side); the next ``reserve_storage_bytes``
    call self-corrects via the next reseed. Acceptable given the
    fail-open posture.
    """
    cached = await get_cache(key)
    if cached is not None:
        return int(cached)

    seeded = await _aggregate_from_db(workspace_id, db)
    # Persist the seed for ~24h; INCRBY preserves the value, only EXPIRE
    # resets it. ``set_cache`` is fine here because we're seeding, not
    # incrementing.
    await set_cache(key, str(seeded), ttl=86400)
    logger.info(
        "storage_quota_seeded_from_db",
        workspace_id=str(workspace_id),
        seeded_bytes=seeded,
    )
    return seeded


async def _aggregate_from_db(workspace_id: UUID, db: AsyncSession) -> int:
    """Sum the committed bytes of ``workspace_id`` the way every other gate does.

    One definition (#1966): ``services/storage_counts.reducible_storage_bytes_stmt``
    — ``status='uploaded'``, not soft-deleted, and in a live context or
    workspace-scoped. ``reserved`` rows are tracked in Redis until
    ``confirm_upload`` flips them; ``failed`` rows, soft-deleted rows and files
    left in soft-deleted contexts (before #1960; backfilled by
    ``cli/backfill_deleted_context_files``) are not committed storage.
    """
    from services.storage_counts import reducible_storage_bytes

    return await reducible_storage_bytes(db, workspace_id)
