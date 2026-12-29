"""Durable ownership barrier; stopping never grants ordinary editing authority."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeVar
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, case, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.sync_identity import SyncPrincipal, load_sync_identity
from auth.workspace_roles import ContextRole
from config.settings import get_settings
from db.base import Base
from models.auth import Context, IdentityLink, User, Workspace
from models.management_schemas import digest
from models.memory import Memory
from models.resource import IndexerState, ResourceEvent
from models.sync_feed import SyncChunk, SyncFeed, SyncRecord, SyncRun
from models.sync_installation import SyncInstallation, SyncService
from models.sync_management import (
    SyncManagedTarget,
    SyncModeOperation,
    SyncResumeCandidate,
    SyncResumePreview,
)
from models.sync_mode_access_schemas import (
    SyncModeAccess,
    SyncModePermissions,
    SyncModeStatus,
    SyncModeTarget,
)
from services.capacity_lock import CapacityPolicy
from services.permission_service import PermissionService
from services.sync_feed_authority import FeedFence, feed_fence, locked, locked_retried
from services.sync_feed_index import index_status
from services.sync_managed_guard import TargetFence, target_fence
from services.workspace_locks import lock_workspace_for_update, lock_workspace_nowait
from utils.datetime import utcnow
from utils.db_helpers import is_lock_not_available
from utils.exceptions import ConflictError, LockBusyError, NotFoundException
from utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T", bound=Base)


@dataclass
class MaintenanceScan:
    """A process continues to the next UUID page even after a failed drain."""

    after: UUID | None = None


_maintenance_scan = MaintenanceScan()


async def discard_pending_runs(db: AsyncSession, iid: UUID) -> None:
    """A generation transition releases old staging slots and payloads atomically."""
    pending = (
        select(SyncRun.id)
        .join(SyncFeed)
        .where(SyncFeed.installation_id == iid, SyncRun.state.in_(["uploading", "prepared"]))
    )
    from services.sync_feed_runs import cleared_diff

    await db.execute(update(SyncChunk).where(SyncChunk.run_id.in_(pending)).values(records=None))
    await db.execute(
        update(SyncRun)
        .where(SyncRun.id.in_(pending))
        .values(
            state="aborted",
            approval_id=None,
            approved_by=None,
            approval_epoch=None,
            **cleared_diff(),
        )
    )


def feed_memory(installation: SyncInstallation) -> ColumnElement[bool]:
    """The live memory rows of a feed record: the join the proof reads (#3069)."""
    return and_(
        Memory.context_id == installation.context_id,
        Memory.resource_id == installation.resource_id,
        Memory.resource_doc_id == SyncRecord.doc_id,
        Memory.deleted_at.is_(None),
    )


def memory_not_current(creator: str | ColumnElement[str]) -> ColumnElement[bool]:
    """A joined memory row that is not the record's current indexed row (#3069).

    ``creator`` is the context creator's id as text, the author every indexed
    row carries. A context without a creator (``NULL``) makes every joined row
    not current: no row can carry an author that does not exist.
    """
    content = case(
        (func.pg_input_is_valid(Memory.content, "jsonb"), cast(Memory.content, JSONB)), else_=None
    )
    return or_(
        Memory.version != 1,
        Memory.resource_version.is_distinct_from(SyncRecord.version),
        Memory.embedding_status != "success",
        Memory.source != "resource_ingest",
        Memory.user_id.is_distinct_from(creator),
        content.is_distinct_from(SyncRecord.payload),
    )


async def canonical_index_complete(
    db: AsyncSession, installation: SyncInstallation, *, feed_id: UUID | None = None
) -> bool:
    """Current rows/deletions prove completeness even when the latest run was a no-op.

    A live record needs exactly one current row (``memory_not_current`` false),
    a deleted record none. ``services.sync_feed_row_proof`` evaluates the same
    two conditions per record and keeps the result for a feed's repeated reads.
    """
    context = await db.get(Context, installation.context_id)
    if context is None:
        return False
    live = feed_memory(installation)
    invalid = await db.scalar(
        select(SyncRecord.id)
        .join(SyncFeed)
        .outerjoin(Memory, live)
        .where(
            SyncFeed.installation_id == installation.id,
            SyncRecord.payload.is_not(None),
            *([SyncRecord.feed_id == feed_id] if feed_id is not None else []),
        )
        .group_by(SyncRecord.id)
        .having(
            or_(
                func.count(Memory.id) != 1,
                func.bool_or(memory_not_current(str(context.created_by))),
            )
        )
        .limit(1)
    )
    deleted = await db.scalar(
        select(SyncRecord.id)
        .join(SyncFeed)
        .join(Memory, live)
        .where(
            SyncFeed.installation_id == installation.id,
            SyncRecord.payload.is_(None),
            *([SyncRecord.feed_id == feed_id] if feed_id is not None else []),
        )
        .limit(1)
    )
    return invalid is None and deleted is None


def management_enabled() -> None:
    """The new controls are opt-in; persisted locks are enforced regardless."""
    if not get_settings().sync_managed_enabled:
        raise NotFoundException("Synchronization management")


async def enroll(db: AsyncSession, installation: SyncInstallation) -> TargetFence:
    """Take an exclusive absent-row fence before enrolling the retained fixed target."""
    fence = await target_fence(db, installation.context_id, exclusive=True)
    if fence.mode is None:
        context = await locked(db, Context, Context.id == installation.context_id, write=True)
        if context is None or context.deleted_at is not None:
            raise NotFoundException("Synchronization target")
        from services.sync_feed_provenance import enrolled_event

        state = await db.scalar(
            select(IndexerState).where(
                IndexerState.resource_pk == installation.resource_pk,
                IndexerState.context_id == installation.context_id,
            )
        )
        ordinary_pending = await db.scalar(
            select(ResourceEvent.id)
            .where(
                ResourceEvent.resource_pk == installation.resource_pk,
                ResourceEvent.id > (state.last_offset if state is not None else 0),
                ~enrolled_event(),
            )
            .limit(1)
        )
        if ordinary_pending is not None:
            raise ConflictError(
                "Drain ordinary ingestion before enrolling synchronization ownership"
            )
        row = SyncManagedTarget(
            installation_id=installation.id,
            resource_pk=installation.resource_pk,
            context_id=installation.context_id,
            mode="feed",
            epoch=1,
            generation=installation.generation,
            event_floor=0,
            stop_event_id=0,
            manual_sleep_mode=context.sleep_mode,
        )
        db.add(row)
        context.sleep_mode = "skip"
        fence.mode, fence.legacy = row, None
        if installation.state == "revoked" or installation.revoked_at is not None:
            # Pre-barrier unlink advanced the installation generation after
            # accepting these receipts. Drain that real historical generation;
            # never acknowledge its still-pending events as obsolete.
            prior = (
                await db.scalars(
                    select(SyncRun.generations[2].as_integer())
                    .join(SyncFeed)
                    .where(
                        SyncFeed.installation_id == installation.id, SyncRun.state == "committed"
                    )
                    .distinct()
                    .limit(2)
                )
            ).all()
            if len(prior) > 1:
                raise ConflictError(
                    "Legacy synchronization generations require operator reconciliation"
                )
            row.mode, row.stop_reason = "stopping", "legacy_unlinked"
            row.drain_generation = prior[0] if prior else installation.generation
            row.stop_event_id = (
                await db.scalar(
                    select(func.max(ResourceEvent.id)).where(
                        ResourceEvent.resource_pk == row.resource_pk
                    )
                )
            ) or 0
        await db.flush()
    if (fence.mode.installation_id, fence.mode.resource_pk) != (
        installation.id,
        installation.resource_pk,
    ):
        raise ConflictError("Synchronization ownership changed")
    return fence


def mode_view(row: SyncManagedTarget) -> dict:
    """No content, private source configuration or credentials leave this status."""
    return {
        "mode": row.mode,
        "epoch": row.epoch,
        "generation": row.generation,
        "stop_event_id": row.stop_event_id,
        "reason": row.stop_reason,
    }


def default_mode_view(installation: SyncInstallation) -> dict:
    """The read-only projection of a retained target that has no ownership row yet."""
    return {
        "mode": "feed",
        "epoch": 1,
        "generation": installation.generation,
        "stop_event_id": 0,
        "reason": None,
    }


def audit_mode(
    db: AsyncSession,
    installation: SyncInstallation,
    action: str,
    actor: str | None,
    *,
    target: SyncManagedTarget,
    retained_feed_ids: Sequence[UUID] = (),
) -> None:
    """Attribute to the actual human or system, never to an impersonated owner."""
    from services.sync_audit import add_audit, current_actor

    add_audit(
        db,
        "sync.management." + action,
        current_actor(actor),
        installation=installation,
        mode=target.mode,
        management_epoch=target.epoch,
        stop_watermark=target.stop_event_id,
        drain_generation=target.drain_generation,
        retained_feed_ids=retained_feed_ids,
    )


async def start_stopping(
    db: AsyncSession, installation: SyncInstallation, reason: str, *, actor: str | None = None
) -> SyncManagedTarget:
    """Workspace lock is held by callers; all unfinished uploads lose authority atomically."""
    fence = await enroll(db, installation)
    row = fence.mode
    assert row is not None
    if row.mode != "feed":
        return row
    row.drain_generation = row.generation
    installation.generation += 1
    row.generation = installation.generation
    row.epoch += 1
    row.mode, row.stop_reason, row.updated_at = "stopping", reason, utcnow()
    row.stop_event_id = (
        await db.scalar(
            select(func.max(ResourceEvent.id)).where(ResourceEvent.resource_pk == row.resource_pk)
        )
    ) or 0
    await discard_pending_runs(db, installation.id)
    for candidate in (
        await db.scalars(
            select(SyncResumeCandidate).where(
                SyncResumeCandidate.installation_id == installation.id, SyncResumeCandidate.active
            )
        )
    ).all():
        candidate.active, candidate.records = False, None
    preview = await db.get(SyncResumePreview, installation.id)
    if preview is not None:
        await db.delete(preview)
    audit_mode(db, installation, "stopping", actor, target=row)
    await db.flush()
    return row


async def finish_stopping(
    db: AsyncSession, installation: SyncInstallation, *, actor: str | None = None
) -> SyncManagedTarget:
    """Exclusive target fence proves no pre-stop SQL/vector writer remains in flight."""
    fence = await enroll(db, installation)
    row = fence.mode
    assert row is not None
    if row.mode != "stopping":
        return row
    state = await db.scalar(
        select(IndexerState).where(
            IndexerState.resource_pk == row.resource_pk, IndexerState.context_id == row.context_id
        )
    )
    if row.stop_event_id and (state is None or state.last_offset < row.stop_event_id):
        raise ConflictError("Synchronization is still draining")
    if state is not None and any(
        item.get("event_id", 0) <= row.stop_event_id
        for item in (state.metrics or {}).get("failed_events", [])
    ):
        raise ConflictError("Repair failed synchronization events before unlocking")
    feeds = (
        await db.scalars(select(SyncFeed).where(SyncFeed.installation_id == installation.id))
    ).all()
    for feed in feeds:
        run = await db.scalar(
            select(SyncRun)
            .where(
                SyncRun.feed_id == feed.id,
                SyncRun.state == "committed",
                SyncRun.base_revision == feed.revision - 1,
            )
            .order_by(SyncRun.base_revision.desc())
            .limit(1)
        )
        if run is not None and await index_status(db, run, feed) not in {"complete", "unchanged"}:
            raise ConflictError("Canonical synchronization data has not finished indexing")
    if not await canonical_index_complete(db, installation):
        raise ConflictError("Canonical synchronization data has not finished indexing")
    context = await locked(db, Context, Context.id == row.context_id, write=True)
    if context is None or context.deleted_at is not None:
        raise NotFoundException("Synchronization target")
    row.mode, row.event_floor, row.updated_at = "manual", row.stop_event_id, utcnow()
    row.epoch += 1
    context.sleep_mode = row.manual_sleep_mode
    audit_mode(db, installation, "manual", actor, target=row)
    await db.flush()
    return row


async def share_locked(db: AsyncSession, model: type[T], *conditions: Any) -> T | None:
    """``FOR SHARE NOWAIT`` for a management read, with the short retry (#2925).

    A human feed read holds the Context row ``FOR UPDATE`` until it commits;
    the retry lets a management read wait it out instead of answering 409. The
    reads call it holding only share locks and with nothing pending, so the
    savepoint of a try flushes nothing. Under the paid write guard (whose commit
    hook a savepoint release fires) it takes one attempt.

    Raises:
        SyncLockBusyError: the row is busy (single attempt; 409 ``RES-002``).
        LockBusyError: the row is still busy after the tries (409 ``RES-002``).
    """
    if db.info.get("paid_integration_write"):
        return await locked(db, model, *conditions)
    return await locked_retried(db, model, *conditions, write=False)


async def lock_management_workspace(db: AsyncSession, wid: UUID, *, shared: bool) -> Workspace:
    """The workspace row lock of :func:`management_boundary`.

    ``shared=False`` (the controls) takes ``FOR UPDATE NOWAIT`` once.
    ``shared=True`` (the reads, #2925) takes ``FOR SHARE NOWAIT`` and, holding
    the ``users`` row, tries again for a moment through ``retry_nowait`` instead
    of waiting. Each try runs in a savepoint whose release fires
    ``before_commit``, which the paid write guard refuses; under that guard a
    shared lock is taken in one attempt, without a savepoint.

    Raises:
        NotFoundException: the workspace is missing or soft-deleted (404).
        LockBusyError: the row is busy (409 ``RES-002``, ``Retry-After: 1``).
    """
    if not shared:
        return await lock_workspace_for_update(db, wid, nowait=True)
    if not db.info.get("paid_integration_write"):
        return await lock_workspace_nowait(db, wid, mode="share")
    try:
        workspace = await db.scalar(
            select(Workspace)
            .where(Workspace.id == wid, Workspace.deleted_at.is_(None))
            .with_for_update(read=True, nowait=True)
            .execution_options(populate_existing=True)
        )
    except DBAPIError as exc:
        if is_lock_not_available(exc):
            raise LockBusyError("Workspace is being modified; retry the operation") from exc
        raise
    if workspace is None:
        raise NotFoundException("Workspace")
    return workspace


@asynccontextmanager
async def management_boundary(
    db: AsyncSession,
    wid: UUID,
    iid: UUID,
    principal: SyncPrincipal,
    *,
    write: bool = True,
    shared: bool = False,
) -> AsyncIterator[tuple[SyncInstallation, Workspace, FeedFence]]:
    """Stopping remains available after revocation/expiry and under a capacity hold.

    ``write`` selects the authority (``integrations:manage`` and Context Editor,
    or ``workspaces:read`` and Viewer); ``shared`` selects the lock mode.

    The controls (``shared=False``: stop, finalize, resume preview, diff and
    confirm, reconnect, and any caller that does not say otherwise) take the
    workspace and installation rows ``FOR UPDATE NOWAIT``. The reads
    (``shared=True``: the mode status, the access profile and the resume receipt
    lookup, #2925) take both rows ``FOR SHARE NOWAIT``, the workspace row with
    a short retry (:func:`lock_management_workspace`), so two reads, or a read
    and a memory save, do not answer 409. ``FOR SHARE`` still conflicts with
    every writer the boundary fences:

    - ownership transfer, role change, member addition, owner erasure and
      workspace soft deletion: ``SELECT ... FOR UPDATE`` on the workspace row
      (``lock_workspace_for_update``);
    - an ``ownership_epoch`` bump or any other ``UPDATE`` of the workspace row,
      and a hard ``DELETE``: the row's ``FOR NO KEY UPDATE`` / ``FOR UPDATE``;
    - the sync state transitions (the controls above, the owner's unlink
      through ``sync_authority``, a billing stop and the maintenance pass):
      ``FOR UPDATE`` on the workspace row, then ``UPDATE`` of the installation
      row; resume confirm, reconnect and provisioning first take it ``FOR
      UPDATE`` in the paid write guard, which waits for an open read;
    - a synchronization worker request: ``FOR NO KEY UPDATE`` on the workspace
      row in its paid write guard (#3075), which also waits for an open read.

    Every writer of the installation row holds the workspace row exclusively, so
    a read holding the workspace share lock never meets one there; it still
    share-locks the installation row so its view stays fenced by the row itself,
    which another ``FOR SHARE`` reader or a foreign-key insert (``FOR KEY
    SHARE``) does not block.
    """
    management_enabled()
    async with feed_fence(db) as fence:
        try:
            await locked(db, User, User.user_id == principal.user_id)
            workspace = await lock_management_workspace(db, wid, shared=shared)
            live = await load_sync_identity(
                db,
                principal.token_hash,
                "integrations:manage" if write else "workspaces:read",
                lock=True,
            )
            row = await locked(
                db,
                SyncInstallation,
                SyncInstallation.id == iid,
                SyncInstallation.workspace_id == wid,
                write=not shared,
            )
            if row is None or (live.user_id, live.client_id) != (
                principal.user_id,
                principal.client_id,
            ):
                raise NotFoundException("Synchronization target")
            service = await locked(db, SyncService, SyncService.service_id == row.service_id)
            if service is None or service.browser_client_id != live.client_id:
                raise NotFoundException("Synchronization target")
            await PermissionService(db).check_context_access(
                live.user_id,
                row.context_id,
                required_role=ContextRole.EDITOR if write else ContextRole.VIEWER,
                capacity=CapacityPolicy.ALLOWED,
                key_workspace_id=wid,
            )
            # Refresh/grant locks prevent a role/reach revocation racing the final commit.
            from services.sync_feed_authority import lock_membership

            await lock_membership(
                db, live.user_id, row, write=write, capacity=CapacityPolicy.ALLOWED
            )
            fence.deadlines.append(live.expires_at)
            yield row, workspace, fence
        except BaseException:
            await db.rollback()
            raise


async def read_mode_access(
    db: AsyncSession, wid: UUID, iid: UUID, principal: SyncPrincipal
) -> SyncModeAccess:
    """Observe current lifecycle rights without enabling canonical data access."""
    async with management_boundary(db, wid, iid, principal, write=False, shared=True) as (
        installation,
        _workspace,
        _fence,
    ):
        from services.sync_provisioning import installation_view

        current = await target_fence(db, installation.context_id)
        if current.mode is None:
            # A row moved away from this retained Context is drift, not an
            # unenrolled target whose conservative default may be projected.
            if await locked(db, SyncManagedTarget, SyncManagedTarget.installation_id == iid):
                raise ConflictError("Synchronization ownership changed")
        elif (
            current.mode.installation_id,
            current.mode.resource_pk,
            current.mode.context_id,
            current.mode.generation,
        ) != (iid, installation.resource_pk, installation.context_id, installation.generation):
            raise ConflictError("Synchronization ownership changed")
        # A capability snapshot must not outlive the Context privacy/linked-owner
        # evidence used to authorize it. Refresh and retain those metadata locks
        # through the final RBAC check and commit, without requiring publication.
        context = await share_locked(db, Context, Context.id == installation.context_id)
        if context is None or context.deleted_at is not None:
            raise NotFoundException("Synchronization target")
        if context.is_private and context.created_by != principal.user_id:
            if context.created_by is None:
                raise NotFoundException("Synchronization target")
            groups = set()
            for user_id in sorted({principal.user_id, context.created_by}):
                link = await share_locked(db, IdentityLink, IdentityLink.user_id == user_id)
                if link is None:
                    raise NotFoundException("Synchronization target")
                groups.add(link.group_id)
            if len(groups) != 1:
                raise NotFoundException("Synchronization target")
        _context, role = await PermissionService(db).check_context_access(
            principal.user_id,
            installation.context_id,
            required_role=ContextRole.VIEWER,
            capacity=CapacityPolicy.ALLOWED,
            key_workspace_id=wid,
        )
        allowed = role in (ContextRole.EDITOR, ContextRole.OWNER)
        status = (
            mode_view(current.mode) if current.mode is not None else default_mode_view(installation)
        )
        target = await installation_view(db, installation)
        result = SyncModeAccess(
            contract_version="sync-mode-access-v1",
            subject=principal.user_id,
            target=SyncModeTarget.model_validate(
                target.model_dump(
                    include={
                        "workspace_id",
                        "installation_id",
                        "resource_pk",
                        "context_id",
                        "endpoint_id",
                        "generation",
                        "target_available",
                    }
                )
            ),
            management=SyncModeStatus.model_validate(status),
            permissions=SyncModePermissions(read=True, stop=allowed, finalize=allowed),
        )
        await db.commit()
        return result


async def operation_receipt(
    db: AsyncSession, iid: UUID, operation_id: UUID, action: str, request: dict, actor: str
) -> SyncModeOperation | None:
    """Immutable retry identity is also bound to the real requesting principal."""
    row = await db.get(SyncModeOperation, (iid, operation_id))
    if row is not None and (
        row.action != action or row.request_hash != digest(request) or row.actor_user_id != actor
    ):
        raise ConflictError("Management operation identity was reused")
    return row


def save_operation(
    db: AsyncSession,
    iid: UUID,
    operation_id: UUID,
    action: str,
    request: dict,
    actor: str,
    result: dict,
) -> None:
    """Commit the result and transition in the same transaction."""
    db.add(
        SyncModeOperation(
            installation_id=iid,
            operation_id=operation_id,
            action=action,
            request_hash=digest(request),
            actor_user_id=actor,
            result=result,
        )
    )


async def control_mode(
    db: AsyncSession,
    wid: UUID,
    iid: UUID,
    principal: SyncPrincipal,
    operation_id: UUID | None = None,
    *,
    finalize: bool = False,
    expected: dict | None = None,
) -> dict:
    """Read metadata or execute one idempotent stop/finalize command."""
    # Without an operation this is the status read: it shares the rows (#2925).
    async with management_boundary(
        db,
        wid,
        iid,
        principal,
        write=operation_id is not None,
        shared=operation_id is None,
    ) as (installation, _workspace, _fence):
        action = "finalize" if finalize else "stop"
        request = {"expected": expected} if expected is not None else {}
        receipt = (
            await operation_receipt(db, iid, operation_id, action, request, principal.user_id)
            if operation_id
            else None
        )
        if receipt is not None:
            result = receipt.result
        else:
            if operation_id is None:
                current = await target_fence(db, installation.context_id)
                if current.mode is None:
                    return default_mode_view(installation)
                target = current.mode
            else:
                enrollment_only = False
                if expected is not None:
                    # Check before enrollment or transition side effects. The workspace
                    # and exclusive target fences also protect the following mutation.
                    current = await target_fence(db, installation.context_id, exclusive=True)
                    observed = (
                        mode_view(current.mode)
                        if current.mode is not None
                        else default_mode_view(installation)
                    )
                    snapshot = {
                        key: observed[key]
                        for key in ("mode", "epoch", "generation", "stop_event_id")
                    }
                    if digest(expected) != digest(snapshot):
                        raise ConflictError("Confirmed management state changed")
                    # The confirmed snapshot of an unenrolled target is a projection.
                    # Enrollment can create a different real state (a target unlinked
                    # before the barrier enrolls as stopping), so a guarded finalize
                    # only enrolls; the client confirms the unlock against that state.
                    enrollment_only = finalize and current.mode is None
                if enrollment_only:
                    target = (await enroll(db, installation)).mode
                elif finalize:
                    target = await finish_stopping(db, installation, actor=principal.user_id)
                else:
                    target = await start_stopping(
                        db, installation, "manual_request", actor=principal.user_id
                    )
            assert target is not None
            result = mode_view(target)
            if operation_id is not None:
                save_operation(db, iid, operation_id, action, request, principal.user_id, result)
        await db.flush()
        await db.commit()
        return result


class SyncTransitionBusyError(ConflictError):
    """A delivery that must stop a legacy installation now, and cannot (409, #2913).

    ``details.reason`` is ``sync_transition_busy``: the publisher retries the
    same delivery. Only an installation without a managed-target row answers
    it; maintenance finishes the stop of a managed one instead.
    """

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "Synchronization is changing; retry the delivery", reason="sync_transition_busy"
        )


async def stop_ineligible_workspace(db: AsyncSession, wid: UUID) -> None:
    """Billing/plan mutations already own Workspace; eligibility loss uses the same barrier.

    An eligible workspace, an unmanaged one and a target already ``stopping``
    or ``manual`` need no transition. The remaining stop runs in a savepoint
    (#2913): when its fence is busy (``ConflictError``) or the legacy target
    cannot be enrolled (``NotFoundException``), only the stop is rolled back.
    A target with a managed row then keeps its mode and the caller's billing
    delivery commits; :func:`maintain_sync_management` retries the stop on its
    next tick. An installation without a managed row is never scanned by
    maintenance, so there the delivery is refused with
    :class:`SyncTransitionBusyError`.

    Raises:
        SyncTransitionBusyError: a legacy installation could not be stopped.
    """
    from services.integration_entitlements import inspect_paid_integration

    installation = await db.scalar(
        select(SyncInstallation).where(SyncInstallation.workspace_id == wid)
    )
    if installation is None:
        return
    # Eligibility is a plain read under the caller's Workspace lock; decide it
    # before any fence, so an eligible delivery never meets a busy one.
    if (await inspect_paid_integration(db, wid, installation.service_id)).allowed:
        return
    try:
        async with db.begin_nested():
            fence = await target_fence(db, installation.context_id)
            if fence.state in (None, "stopping", "manual"):
                return
            await start_stopping(db, installation, "entitlement_ended")
    except (ConflictError, NotFoundException) as exc:
        # The rollback to the savepoint released the fences and row locks the
        # stop took and discarded its rows; the caller's own writes, flushed
        # before the savepoint, and its Workspace lock are kept.
        managed = await db.scalar(
            select(SyncManagedTarget.installation_id).where(
                SyncManagedTarget.context_id == installation.context_id
            )
        )
        if managed is None and not get_settings().sync_managed_enabled:
            return  # no target fence applies: nothing to stop
        logger.warning(
            "sync_stop_deferred" if managed is not None else "sync_stop_refused",
            workspace_id=str(wid),
            installation_id=str(installation.id),
            error=type(exc).__name__,
        )
        if managed is None:
            raise SyncTransitionBusyError() from exc


def _maintenance_page(after: UUID | None) -> Select[UUID]:
    """One scan page of targets whose workspace is live, in installation order.

    A soft-deleted workspace keeps its installation and target rows until a hard
    delete cascades them; maintenance has nothing to do for it and skips it.
    """
    query = (
        select(SyncManagedTarget.installation_id)
        .join(SyncInstallation, SyncInstallation.id == SyncManagedTarget.installation_id)
        .join(Workspace, Workspace.id == SyncInstallation.workspace_id)
        .where(Workspace.deleted_at.is_(None))
        .order_by(SyncManagedTarget.installation_id)
        .limit(100)
    )
    if after is not None:
        query = query.where(SyncManagedTarget.installation_id > after)
    return query


async def _maintain_installation(db: AsyncSession, iid: UUID) -> None:
    """Recover one installation; a conflict keeps stopping durable and stays quiet."""
    from models.sync_management import SyncResumeCandidate, SyncResumePreview

    try:
        installation = await db.get(SyncInstallation, iid)
        if installation is None:
            return
        await lock_workspace_for_update(db, installation.workspace_id, nowait=True)
        await stop_ineligible_workspace(db, installation.workspace_id)
        target = await db.get(SyncManagedTarget, iid)
        if target is not None and target.mode == "stopping":
            await finish_stopping(db, installation)
        if target is not None:
            target.updated_at = utcnow()
        for candidate in (
            await db.scalars(
                select(SyncResumeCandidate).where(
                    SyncResumeCandidate.installation_id == iid,
                    SyncResumeCandidate.expires_at <= utcnow(),
                    SyncResumeCandidate.records.is_not(None),
                )
            )
        ).all():
            candidate.active, candidate.records = False, None
        preview = await db.get(SyncResumePreview, iid)
        if preview is not None and utcnow() >= preview.expires_at:
            await db.delete(preview)
        await db.flush()
        await db.commit()
    except ConflictError:
        # Keep stopping durable even when finalization cannot yet succeed.
        await db.rollback()
        try:
            installation = await db.get(SyncInstallation, iid)
            if installation is not None:
                await lock_workspace_for_update(db, installation.workspace_id, nowait=True)
                await stop_ineligible_workspace(db, installation.workspace_id)
                target = await db.get(SyncManagedTarget, iid)
                if target is not None:
                    target.updated_at = utcnow()
                await db.flush()
                await db.commit()
        except ConflictError:
            await db.rollback()


async def maintain_sync_management(db: AsyncSession) -> None:
    """Bounded periodic recovery catches clock expiry and crashes while retaining failed locks.

    Each installation is handled on its own: an error for one is rolled back and
    logged, and the scan continues with the next one.
    """
    rows = (await db.scalars(_maintenance_page(_maintenance_scan.after))).all()
    if not rows and _maintenance_scan.after is not None:
        _maintenance_scan.after = None
        rows = (await db.scalars(_maintenance_page(None))).all()
    if rows:
        # Progress even when every selected target is busy or awaits operator repair.
        _maintenance_scan.after = rows[-1]
    await db.rollback()
    for iid in rows:
        try:
            await _maintain_installation(db, iid)
        except Exception as exc:
            await db.rollback()
            logger.error(
                "sync_maintenance_installation_failed",
                installation_id=str(iid),
                error_type=type(exc).__name__,
                error=str(exc),
            )
        finally:
            await db.rollback()
